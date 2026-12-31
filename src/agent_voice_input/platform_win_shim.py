"""Shared Windows ``win_shim`` platform base (WSL2 + future native Windows, Layer 3).

Owns the single ``win_shim`` JSONL RPC state machine, WASAPI recording generation
tracking, ``_rec_session`` ownership, HUD/beep dispatch, clipboard protection,
``SendInput`` paste choreography, and anti-cross-talk foreground rechecks.
Subclasses supply only thin host-specific launch, standalone probe, and optional
fallback audio hooks.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping

from ._remote_probe import _is_uuid_or_trunc_token
from .app_scope import (
    WINDOWS_TERMINALS,
    is_dedicated_ssh_client_window,
    is_windows_terminal_process,
    normalize_app_token,
    resolve_windows_paste_chord,
)
from .cancel import CancelToken, OperationCancelled, deadline_after, sleep_cooperative, step_timeout
from .config import Config, ConfigError, redact_secrets, validate_hotkey_for_platform
from .deferred_paste import (
    extract_windows_title_anchor,
    normalize_explicit_windows_shell_title,
)
from .hud import resolve_ui_language
from .platform_common import (
    DeferredProbeResult,
    ForegroundWindow,
    JsonlShimMixin,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteHoldDeadlineTracker,
    PasteOutcome,
    _ShimWriter,
    _ShimWriteTimeout,
    effective_paste_hold_timeout_sec,
    foreground_identity_matches,
    idle_paste_hold_timeout_sec,
    invoke_max_duration_callback,
    invoke_recorder_lost_callback,
    invoke_recorder_recovered_callback,
    invoke_same_window_verifier,
    invoke_silence_alert_callback,
    make_once_commit_guard,
    _TITLE_ASCII_WS,
    normalize_terminal_title_for_drift,
    parse_consumed_fallback_ids,
    parse_deferred_probe_reply,
    parse_optional_int,
    silence_peak_threshold,
    stream_key_test_proc,
)
from .remote_foreground import parse_window_host_tag

SHIM_SCRIPT = Path(__file__).resolve().with_name("win_shim.ps1")
WIN_SHIM_DIR = Path(__file__).resolve().with_name("win_shim")
logger = logging.getLogger(__name__)
WIN_SHIM_COLD_TIMEOUT_SEC: float = 180.0
WIN_SLOW_START_NOTICE_SEC: float = 2.0
WIN_FG_PROBE_BUDGET_SEC: float = 3.0
WIN_STANDALONE_FG_PROBE_TIMEOUT_SEC: float = 5.0
WIN_DELIVER_WORK_BUDGET_SEC: float = 8.0
WIN_DELIVER_FG_RECHECK_BUDGET_SEC: float = 3.0
WIN_DEFERRED_MIN_NATIVE_DEADLINE_MS: int = 200
WIN_DEFERRED_RPC_HEADROOM_SEC: float = 0.30
# Keep aligned with win_shim/ClipboardGuard.cs ClipRestoreDelayMs (1200ms).
WIN_CLIP_RESTORE_DELAY_SEC: float = 1.2
WIN_WASAPI_REC_START_TIMEOUT_SEC: float = 8.0
WIN_COLD_START_PROGRESS_MSG: str = (
    "[agent-voice-input] Initializing Windows helper "
    "(first run may compile C# shim and trigger Windows Defender; Ctrl+C to cancel)..."
)


def _build_win_paste_title_guards(origin_window: ForegroundWindow | None) -> tuple[bool, dict[str, Any]]:
    """Build mutually exclusive Windows/WSL2 terminal title guards shared by live & deferred paste."""
    if origin_window is None:
        return False, {}
    origin_proc = normalize_app_token(origin_window.process)
    is_term_guard = is_windows_terminal_process(origin_proc) or is_dedicated_ssh_client_window(
        origin_window, is_windows=True
    )
    if not is_term_guard:
        return False, {}
    _, host_ambiguous, host_malformed = parse_window_host_tag(origin_window.title)
    if host_ambiguous or host_malformed:
        norm = normalize_terminal_title_for_drift(origin_window.title)
        guards: dict[str, Any] = {"expect_host_tag": "__ambiguous__"}
        if norm:
            guards["expect_title"] = norm
        return True, guards
    anchor = extract_windows_title_anchor(origin_window.title)
    if anchor is None:
        # Generic bare-shell titles are excluded from deferred auto-paste, but live immediate
        # paste still keeps expect_title so switching to a differently titled tab is caught.
        norm = normalize_terminal_title_for_drift(origin_window.title)
        return True, ({"expect_title": norm} if norm else {})
    kind, val = anchor
    if kind == "tok":
        tok, host_tag, cli = val
        guards = {"expect_session_token": tok, "expect_host_tag": host_tag}
        # Deliberate exception: omit expect_cli for bare (non-explicit) UUID origins so free-text
        # CLI words never trip paste guards; reverse checks rely on window identity + UUIDv4 2^-32 randomness.
        if cli or not _is_uuid_or_trunc_token(tok):
            guards["expect_cli"] = cli
        return True, guards
    if kind == "shell":
        return True, {"expect_shell_title": str(val)}
    return True, {"expect_title": str(val)}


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


def build_win_shim_ps_prefix(
    ps_exe: str,
    script_host_path: str,
    *,
    non_interactive: bool = True,
) -> list[str]:
    """Build standard Windows PowerShell 5.1 STA invocation prefix for ``win_shim.ps1``."""
    cmd = [ps_exe, "-NoProfile"]
    if non_interactive:
        cmd.append("-NonInteractive")
    cmd.extend(["-Sta", "-ExecutionPolicy", "Bypass", "-File", script_host_path])
    return cmd


def _format_win_shim_cache_dir(
    cache_dir: Path | str,
    to_host_path: Callable[[str | Path], str],
) -> str:
    raw_cache = str(cache_dir).strip()
    if (len(raw_cache) >= 2 and raw_cache[1] == ":") or raw_cache.startswith("\\\\"):
        return raw_cache
    return to_host_path(raw_cache)


def run_win_shim_self_check_cmd(
    mode: str = "self-check",
    *,
    resolve_ps_exe: Callable[[Mapping[str, str] | None], str | None],
    to_host_path: Callable[[str | Path], str],
    missing_ps_error: str,
    env: Mapping[str, str] | None = None,
    cache_dir: Path | str | None = None,
    timeout: float = 60.0,
    script_path: Path = SHIM_SCRIPT,
    subprocess_run: Callable[..., Any] = subprocess.run,
    extra_run_kwargs: Mapping[str, Any] | None = None,
) -> tuple[bool, dict[str, Any], str]:
    """Run ``win_shim.ps1 -Mode self-check`` (or ``clip-self-check``) headlessly with closed stdin."""
    if mode not in ("self-check", "clip-self-check"):
        raise ValueError(f"unsupported win_shim self-check mode: {mode!r}")
    ps_exe = resolve_ps_exe(env)
    if not ps_exe:
        return False, {}, missing_ps_error
    try:
        cmd = [
            *build_win_shim_ps_prefix(ps_exe, to_host_path(script_path), non_interactive=True),
            "-Mode",
            mode,
        ]
        if cache_dir is not None and str(cache_dir).strip():
            cmd.extend(["-CacheDir", _format_win_shim_cache_dir(cache_dir, to_host_path)])
        run_kw: dict[str, Any] = dict(extra_run_kwargs) if extra_run_kwargs else {}
        p = subprocess_run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=None if env is None else dict(env),
            timeout=timeout,
            check=False,
            **run_kw,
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


def probe_win_shim_host(
    cfg: Config,
    *,
    resolve_ps_exe: Callable[[Mapping[str, str] | None], str | None],
    to_host_path: Callable[[str | Path], str],
    env: Mapping[str, str] | None = None,
    cache_dir: Path | str | None = None,
    announce_slow: bool = False,
    slow_notice_sec: float = WIN_SLOW_START_NOTICE_SEC,
    slow_notice_msg: str = WIN_COLD_START_PROGRESS_MSG,
    timeout: float = WIN_SHIM_COLD_TIMEOUT_SEC,
    script_path: Path = SHIM_SCRIPT,
    subprocess_run: Callable[..., Any] = subprocess.run,
    extra_run_kwargs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run ``win_shim.ps1 -Mode probe`` and parse PowerShell/WASAPI/foreground metadata."""
    raw_env = os.environ if env is None else env
    info: dict[str, Any] = {
        "powershell_ok": False,
        "winmm_devs": 0,
        "fg_process": "",
        "fg_title": "",
    }
    ps_exe = resolve_ps_exe(raw_env)
    if not ps_exe:
        return info
    slow_timer: threading.Timer | None = None
    if announce_slow:
        def _emit_slow_notice() -> None:
            try:
                print(slow_notice_msg, file=sys.stderr, flush=True)
            except Exception:
                pass

        slow_timer = threading.Timer(slow_notice_sec, _emit_slow_notice)
        slow_timer.daemon = True
        slow_timer.start()
    try:
        cmd = [
            *build_win_shim_ps_prefix(ps_exe, to_host_path(script_path), non_interactive=True),
            "-Mode",
            "probe",
        ]
        if cache_dir is not None and str(cache_dir).strip():
            cmd.extend(["-CacheDir", _format_win_shim_cache_dir(cache_dir, to_host_path)])
        run_kw: dict[str, Any] = dict(extra_run_kwargs) if extra_run_kwargs else {}
        p = subprocess_run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(raw_env),
            timeout=timeout,
            check=False,
            **run_kw,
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


def build_win_shim_key_test_cmd(
    cfg: Config,
    *,
    hotkey_platform: str,
    ps_exe: str,
    script_host_path: str,
    seconds: int = 10,
    validated_hotkey: str | None = None,
    cache_dir_host_path: str | None = None,
) -> list[str]:
    """Build ``win_shim.ps1 -Mode key-test`` command line for WSL2 or native Windows."""
    hk = (
        validated_hotkey
        if validated_hotkey is not None
        else validate_hotkey_for_platform(cfg.hotkey.key, hotkey_platform)
    )
    cmd = [
        *build_win_shim_ps_prefix(ps_exe, script_host_path, non_interactive=False),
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
    if cache_dir_host_path and cache_dir_host_path.strip():
        cmd.extend(["-CacheDir", cache_dir_host_path.strip()])
    return cmd


def run_win_shim_key_test(
    cfg: Config,
    *,
    hotkey_platform: str,
    resolve_ps_exe: Callable[[Mapping[str, str] | None], str | None],
    to_host_path: Callable[[str | Path], str],
    missing_ps_error: str,
    seconds: int = 10,
    env: Mapping[str, str] | None = None,
    cache_dir: Path | str | None = None,
    script_path: Path = SHIM_SCRIPT,
    stream_fn: Callable[..., int] = stream_key_test_proc,
    extra_popen_kwargs: Mapping[str, Any] | None = None,
) -> int:
    """Validate hotkey and stream ``win_shim.ps1 -Mode key-test`` output."""
    hk = validate_hotkey_for_platform(cfg.hotkey.key, hotkey_platform)
    ps_exe = resolve_ps_exe(env)
    if not ps_exe:
        raise RuntimeError(missing_ps_error)
    cache_dir_host = (
        _format_win_shim_cache_dir(cache_dir, to_host_path)
        if cache_dir is not None and str(cache_dir).strip()
        else None
    )
    cmd = build_win_shim_key_test_cmd(
        cfg,
        hotkey_platform=hotkey_platform,
        ps_exe=ps_exe,
        script_host_path=to_host_path(script_path),
        seconds=seconds,
        validated_hotkey=hk,
        cache_dir_host_path=cache_dir_host,
    )
    if extra_popen_kwargs:
        return stream_fn(cmd, env=env, extra_popen_kwargs=extra_popen_kwargs)
    if env is not None:
        return stream_fn(cmd, env=env)
    return stream_fn(cmd)


@dataclass(slots=True)
class _RecordingSession:
    """Single-generation recording session state owned under ``_winmm_state_lock``."""

    gen: int
    seq_id: int | None = None
    mode: str = ""
    starting: bool = False
    rpc_dispatched: bool = False
    writer: Any = None
    pending_lost_reason: str = ""
    pending_recovered_gaps: list[int] = field(default_factory=list)
    pending_silence_state: str = ""
    pending_max_duration: bool = False


class WinShimPlatformBase(JsonlShimMixin):
    """Shared ``win_shim`` JSONL bridge, WASAPI capture, HUD, and delivery base class."""

    _shim_graceful = False
    _shim_ready_timeout = WIN_SHIM_COLD_TIMEOUT_SEC
    _shim_label = "win_shim"
    _deferred_platform_kind = "windows"
    clipboard_paste_settle_sec: float = WIN_CLIP_RESTORE_DELAY_SEC
    async_clipboard_restore_sec: float = WIN_CLIP_RESTORE_DELAY_SEC

    def _host_ui_culture(self) -> str | None:
        # Always pass a string ("" when omitted) so HUD language tracks Windows UI culture.
        return self._win_ui_culture

    def __init__(
        self,
        cfg: Config,
        *,
        env: Mapping[str, str] | None = None,
        shim_cmd_factory: Callable[[], list[str]] | None = None,
        use_wasapi: bool = True,
    ) -> None:
        self.cfg = cfg
        self.env = dict(os.environ if env is None else env)
        self._shim_cmd_factory = shim_cmd_factory
        self._primary_winmm = bool(use_wasapi)
        self._use_winmm = self._primary_winmm
        self.last_audio_error = ""
        self._last_startup_stats: dict[str, Any] = {}
        # Recording lifecycle invariants:
        # - Lock order: NEVER nest _winmm_state_lock with JsonlShimMixin._shim_lock (or run shim
        #   RPC / subprocess I/O under either lock).
        # - _winmm_gen is monotonic across primary and fallback captures; active per-generation
        #   state lives in _rec_session (_RecordingSession | None). stop_recording() bumps
        #   _winmm_gen and detaches _rec_session before releasing _winmm_state_lock to invalidate
        #   in-flight start_recording(), rolling back the full session (including buffered early
        #   events) only on zero-byte write timeout ("not_sent") if no newer generation intervened.
        # - sess.starting buffers early rec_lost/rec_recovered/rec_silent/rec_max_duration events
        #   arriving before rec_start replies; sess.rpc_dispatched marks that rec_start is about to
        #   be / has been sent to sess.writer so concurrent stop/cancel targets that writer.
        # - sess.writer pins rec_stop/rec_release/reap operations to the shim instance that
        #   started the capture; _reap_unowned_writer() never poisons a writer owned by an active gen.
        self._winmm_state_lock = threading.Lock()
        self._winmm_gen = 0
        self._rec_session: _RecordingSession | None = None
        self._last_clipboard_paste_mono: float = 0.0
        self._recorder_lost_cb: Callable[..., Any] | None = None
        self._recorder_recovered_cb: Callable[..., Any] | None = None
        self._silence_alert_cb: Callable[..., Any] | None = None
        self._max_duration_cb: Callable[..., Any] | None = None
        self._paste_hold_timeout_sec: float | None = None
        self._rec_stop_timeout_sec: float = 15.0
        self._init_shim_bridge()

    # ------------------------------------------------------------------
    # Thin subclass hooks (overridden by host-specific subclasses)
    # ------------------------------------------------------------------

    def _hotkey_platform_name(self) -> str:
        return "windows"

    def _resolve_powershell_exe(self) -> str | None:
        raise NotImplementedError("subclass must implement _resolve_powershell_exe()")

    def _missing_powershell_error(self) -> str:
        return "Windows PowerShell 5.1 not found"

    def _to_host_path(self, path: str | Path, *, timeout: float = 5.0) -> str:
        del timeout
        return os.fspath(Path(path))

    def _standalone_subprocess_kwargs(self) -> dict[str, Any]:
        return {}

    def _standalone_subprocess_run(self) -> Callable[..., Any]:
        return subprocess.run

    def _standalone_clock(self) -> Callable[[], float]:
        return time.monotonic

    def _standalone_cache_dir(self) -> Path | str | None:
        return None

    def _resolve_shim_launch_prefix(self) -> list[str]:
        ps_exe = self._resolve_powershell_exe()
        if not ps_exe:
            raise RuntimeError(self._missing_powershell_error())
        return build_win_shim_ps_prefix(ps_exe, self._to_host_path(SHIM_SCRIPT), non_interactive=True)

    def _probe_standalone_without_shim(self, *, probe_deadline: float) -> ForegroundWindow:
        try:
            ps_exe = self._resolve_powershell_exe()
        except NotImplementedError:
            return ForegroundWindow(origin_drifted=True)
        if not ps_exe:
            return ForegroundWindow(origin_drifted=True)
        clock = self._standalone_clock()
        try:
            rem_path = probe_deadline - clock()
            if rem_path <= 0.0:
                return ForegroundWindow(origin_drifted=True)
            win_shim_path = self._to_host_path(SHIM_SCRIPT, timeout=rem_path)
            cache_dir = self._standalone_cache_dir()
            cache_dir_host = (
                _format_win_shim_cache_dir(
                    cache_dir,
                    lambda p: self._to_host_path(p, timeout=max(0.01, probe_deadline - clock())),
                )
                if cache_dir is not None and str(cache_dir).strip()
                else ""
            )
            rem_ps = probe_deadline - clock()
            if rem_ps <= 0.0:
                return ForegroundWindow(origin_drifted=True)
            cmd = [
                *build_win_shim_ps_prefix(ps_exe, win_shim_path, non_interactive=True),
                "-Mode",
                "probe",
            ]
            if cache_dir_host:
                cmd.extend(["-CacheDir", cache_dir_host])
            p = self._standalone_subprocess_run()(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=dict(self.env),
                timeout=rem_ps,
                check=False,
                **self._standalone_subprocess_kwargs(),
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
        ui_cult = str(d.get("ui_culture") or "").strip()
        if ui_cult:
            self._win_ui_culture = ui_cult
        hwnd = int(d.get("hwnd") or 0)
        proc = str(d.get("process") or "")
        title = str(d.get("title") or "")
        pid = int(d.get("pid") or 0)
        if hwnd <= 0 and not proc and not title:
            return ForegroundWindow(origin_drifted=True)
        return ForegroundWindow(hwnd, proc, title, pid=pid)

    def _idle_audio_backend_name(self) -> str:
        return "winmm"

    def _is_fallback_capture_mode_locked(self) -> bool:
        return False

    def _can_fallback_from_wasapi_error(self, exc: Exception, *, loopback: bool) -> bool:
        del exc, loopback
        return False

    def _prepare_fallback_capture_locked(self, *, seq_id: int | None) -> int:
        del seq_id
        return 0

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
        del gen, runtime_dir, seq_id, cancel_token, fallback_error, loopback
        raise RuntimeError(f"{type(self).__name__} has no fallback audio capture backend")

    def _stop_fallback_capture(self, *, drain_sec: float, next_gen: int) -> tuple[bytes, str]:
        del drain_sec, next_gen
        return b"", "winmm"

    def startup_stats(self) -> dict[str, Any]:
        """Return read-only startup metrics for the active/last capture."""
        with self._winmm_state_lock:
            return dict(self._last_startup_stats)

    def switch_to_fallback_audio(self) -> bool:
        """Switch to an optional fallback audio backend if the host supports one."""
        return False

    # ------------------------------------------------------------------
    # Shared state, callbacks, and shim internal events
    # ------------------------------------------------------------------

    @property
    def is_recording(self) -> bool:
        with self._winmm_state_lock:
            sess = self._rec_session
            return sess is not None and (bool(sess.mode) or sess.starting)

    def set_recorder_lost_callback(self, cb: Callable[..., Any] | None) -> None:
        self._recorder_lost_cb = cb

    def set_recorder_recovered_callback(self, cb: Callable[..., Any] | None) -> None:
        self._recorder_recovered_cb = cb

    def set_silence_alert_callback(self, cb: Callable[..., Any] | None) -> None:
        self._silence_alert_cb = cb

    def set_max_duration_callback(self, cb: Callable[..., Any] | None) -> None:
        self._max_duration_cb = cb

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
        if ev not in ("rec_lost", "rec_recovered", "rec_silent", "rec_audio_active", "rec_max_duration"):
            return
        ev_gen = self._parse_event_rec_gen(msg)
        if ev_gen <= 0:
            return
        if ev == "rec_lost":
            reason = str(msg.get("reason") or "wasapi_device_lost").strip() or "wasapi_device_lost"
            should_fire = False
            ev_seq: int | None = None
            with self._winmm_state_lock:
                sess = self._rec_session
                if sess is None or ev_gen != sess.gen:
                    return
                if sess.mode == "winmm":
                    self.last_audio_error = reason
                    should_fire = True
                    ev_seq = sess.seq_id
                elif sess.starting:
                    sess.pending_lost_reason = reason
            if should_fire:
                invoke_recorder_lost_callback(self._recorder_lost_cb, ev_seq)
        elif ev == "rec_recovered":
            try:
                gap_ms = int(msg.get("gap_ms") or 0)
            except (TypeError, ValueError):
                gap_ms = 0
            should_fire_rec = False
            rec_seq: int | None = None
            with self._winmm_state_lock:
                sess = self._rec_session
                if sess is None or ev_gen != sess.gen:
                    return
                if sess.mode == "winmm":
                    should_fire_rec = True
                    rec_seq = sess.seq_id
                elif sess.starting:
                    sess.pending_recovered_gaps.append(gap_ms)
            if should_fire_rec:
                invoke_recorder_recovered_callback(self._recorder_recovered_cb, gap_ms, rec_seq)
        elif ev == "rec_silent":
            reason = str(msg.get("reason") or "").strip().lower()
            if reason not in ("all_zero", "low_level"):
                return
            should_fire_sil = False
            sil_seq: int | None = None
            with self._winmm_state_lock:
                sess = self._rec_session
                if sess is None or ev_gen != sess.gen:
                    return
                if sess.mode == "winmm":
                    should_fire_sil = True
                    sil_seq = sess.seq_id
                elif sess.starting:
                    sess.pending_silence_state = reason
            if should_fire_sil:
                invoke_silence_alert_callback(self._silence_alert_cb, sil_seq, reason)
        elif ev == "rec_audio_active":
            should_fire_act = False
            act_seq: int | None = None
            with self._winmm_state_lock:
                sess = self._rec_session
                if sess is None or ev_gen != sess.gen:
                    return
                if sess.mode == "winmm":
                    should_fire_act = True
                    act_seq = sess.seq_id
                elif sess.starting:
                    sess.pending_silence_state = ""
            if should_fire_act:
                invoke_silence_alert_callback(self._silence_alert_cb, act_seq, "active")
        else:
            should_fire_max = False
            max_seq: int | None = None
            with self._winmm_state_lock:
                sess = self._rec_session
                if sess is None or ev_gen != sess.gen:
                    return
                if sess.mode == "winmm":
                    should_fire_max = True
                    max_seq = sess.seq_id
                elif sess.starting:
                    sess.pending_max_duration = True
            if should_fire_max:
                invoke_max_duration_callback(self._max_duration_cb, max_seq)

    # ------------------------------------------------------------------
    # Bridge launch, foreground queries, and beep
    # ------------------------------------------------------------------

    def _build_win_shim_bridge_args(self, hotkey: str) -> list[str]:
        return [
            "-Mode",
            "bridge",
            "-Hotkey",
            hotkey,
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

    def _build_shim_cmd(
        self, *, stop_evt: threading.Event | None = None
    ) -> list[str]:
        del stop_evt
        if self._shim_cmd_factory is not None:
            return self._shim_cmd_factory()
        try:
            hk = validate_hotkey_for_platform(self.cfg.hotkey.key, self._hotkey_platform_name())
        except ConfigError as exc:
            self.last_shim_error = redact_secrets(str(exc), self.env, cfg=self.cfg)
            raise
        prefix = self._resolve_shim_launch_prefix()
        return [*prefix, *self._build_win_shim_bridge_args(hk)]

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
            # Never fall back to a 180s cold PowerShell probe on hot paths;
            # mark origin_drifted=True so win_shim.ps1 cannot match an arbitrary terminal.
            return ForegroundWindow(origin_drifted=True)
        rpc_to = step_timeout(WIN_FG_PROBE_BUDGET_SEC, deadline, min_sec=0.05, clock=time.monotonic)
        if rpc_to is None:
            return ForegroundWindow(origin_drifted=True)
        try:
            r = self._shim_rpc(
                {"cmd": "fg_window"},
                timeout_sec=rpc_to,
                allow_retry=False,
                deadline=deadline,
                cancel_token=cancel_token,
            )
        except (Exception, OperationCancelled):
            return ForegroundWindow(origin_drifted=True)
        if not isinstance(r, dict) or r.get("ok") is False or "error" in r:
            return ForegroundWindow(origin_drifted=True)
        hwnd = int(r.get("hwnd") or 0)
        proc = str(r.get("process") or "")
        title = str(r.get("title") or "")
        pid = int(r.get("pid") or 0)
        if hwnd <= 0 and not proc and not title:
            return ForegroundWindow(origin_drifted=True)
        return ForegroundWindow(hwnd, proc, title, pid=pid)

    get_foreground_window._accepts_cancel_token = True  # type: ignore[attr-defined]

    def capture_lightweight_origin(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        """Capture lightweight foreground window identity synchronously before startup/reply."""
        return self.get_foreground_window(deadline=deadline, cancel_token=cancel_token)

    def probe_standalone_foreground_window(
        self, *, timeout_sec: float = WIN_STANDALONE_FG_PROBE_TIMEOUT_SEC
    ) -> ForegroundWindow:
        """Bounded one-shot foreground sample for standalone CLI commands (``once`` / ``retry``).

        Uses the active managed shim if already running; otherwise delegates to the host's
        bounded one-shot probe so standalone ``once`` / ``retry`` retain same-window auto-paste
        and session binding without risking 180s probes on daemon hot paths.
        """
        eff_to = max(0.1, float(timeout_sec))
        probe_deadline = deadline_after(eff_to, clock=time.monotonic)
        if self._has_managed_shim():
            return self.get_foreground_window(deadline=probe_deadline)
        return self._probe_standalone_without_shim(probe_deadline=probe_deadline)

    def beep(self, kind: str) -> None:
        if self.cfg.audio.beep and self._has_managed_shim():
            try:
                self._enqueue_shim_async(
                    {"cmd": "beep", "kind": kind, "seq_id": 0},
                    deadline_sec=0.5,
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # WASAPI recording lifecycle
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_startup_reopen_count(raw: Any) -> int:
        if isinstance(raw, bool) or raw is None:
            return 0
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return 0
        return max(0, min(3, val))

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
                sess = _RecordingSession(gen=my_gen, seq_id=seq_id, starting=True)
                self._rec_session = sess
            floor_db = float(self.cfg.audio.floor_dbfs)
            req: dict[str, Any] = {
                "cmd": "rec_start",
                "rec_gen": my_gen,
                "floor_dbfs": floor_db,
                "silence_peak_threshold": silence_peak_threshold(floor_db),
            }
            max_dur = float(self.cfg.audio.max_duration_sec)
            if max_dur > 0.0:
                req["max_duration_sec"] = max_dur
            if eff_loopback:
                req["loopback"] = True

            target_writer: Any = None
            sent_writer_ref: list[Any] = [None]

            def _on_rec_start_sent(w: Any) -> None:
                sent_writer_ref[0] = w

            try:
                if not self._ensure_shim(cancel_token=cancel_token):
                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    raise RuntimeError(self.last_shim_error or f"{self._shim_label} unavailable")
                target_writer = self._current_shim_writer()
                if target_writer is None:
                    if not self._ensure_shim(cancel_token=cancel_token):
                        if cancel_token is not None:
                            cancel_token.checkpoint()
                        raise RuntimeError(self.last_shim_error or f"{self._shim_label} unavailable")
                    target_writer = self._current_shim_writer()
                    if target_writer is None:
                        raise BrokenPipeError("shim_not_running")
                with self._winmm_state_lock:
                    if cancel_token is not None and cancel_token.is_cancelled():
                        cancel_token.checkpoint()
                    if self._closed or self._rec_session is not sess:
                        raise self._classify_wasapi_start_error("mic_busy:wasapi_aborted")
                    sess.rpc_dispatched = True
                    sess.writer = target_writer
                res = (
                    self._shim_rpc(
                        req,
                        timeout_sec=WIN_WASAPI_REC_START_TIMEOUT_SEC,
                        allow_retry=False,
                        target_writer=target_writer,
                        cancel_token=cancel_token,
                        on_sent=_on_rec_start_sent,
                    )
                    or {}
                )
            except OperationCancelled:
                discard_writer = sent_writer_ref[0]
                should_discard_cancel = False
                with self._winmm_state_lock:
                    if self._rec_session is sess:
                        should_discard_cancel = (discard_writer is not None) and not self._closed
                        self._rec_session = None
                if should_discard_cancel and discard_writer is not None:
                    self._enqueue_wasapi_discard(my_gen, discard_writer)
                raise
            except Exception as shim_exc:
                cancelled_err = cancel_token is not None and cancel_token.is_cancelled()
                fb_gen = 0
                should_discard_winmm = False
                discard_writer_err = sent_writer_ref[0] or target_writer
                with self._winmm_state_lock:
                    if self._rec_session is sess:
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
                        self._rec_session = None
                        if (
                            not cancelled_err
                            and not self._closed
                            and self._can_fallback_from_wasapi_error(
                                shim_exc, loopback=eff_loopback
                            )
                        ):
                            fb_gen = self._prepare_fallback_capture_locked(seq_id=seq_id)
                if should_discard_winmm and discard_writer_err is not None:
                    self._enqueue_wasapi_discard(my_gen, discard_writer_err)
                if cancelled_err and cancel_token is not None:
                    cancel_token.checkpoint()
                self.last_audio_error = str(shim_exc)
                if fb_gen:
                    self._start_fallback_capture(
                        fb_gen,
                        runtime_dir,
                        seq_id=seq_id,
                        cancel_token=cancel_token,
                        fallback_error=str(shim_exc),
                        loopback=False,
                    )
                    return
                raise
            reopen_cnt = self._parse_startup_reopen_count(res.get("startup_reopen_count"))
            if res.get("ok"):
                early_lost = ""
                early_gaps: list[int] = []
                early_silence = ""
                early_max_dur = False
                stale_ok = False
                cancelled_ok = False
                with self._winmm_state_lock:
                    cancelled_ok = cancel_token is not None and cancel_token.is_cancelled()
                    if cancelled_ok or self._closed or self._rec_session is not sess:
                        stale_ok = True
                        if self._rec_session is sess:
                            self._rec_session = None
                    else:
                        sess.starting = False
                        sess.rpc_dispatched = False
                        sess.mode = "winmm"
                        self._last_startup_stats = {"reopen_count": reopen_cnt} if reopen_cnt > 0 else {}
                        early_lost = sess.pending_lost_reason
                        sess.pending_lost_reason = ""
                        early_gaps = list(sess.pending_recovered_gaps)
                        sess.pending_recovered_gaps.clear()
                        early_silence = sess.pending_silence_state
                        sess.pending_silence_state = ""
                        early_max_dur = sess.pending_max_duration
                        sess.pending_max_duration = False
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
                elif early_max_dur:
                    invoke_max_duration_callback(self._max_duration_cb, seq_id)
                return
            with self._winmm_state_lock:
                if self._rec_session is sess:
                    self._rec_session = None
            if cancel_token is not None and cancel_token.is_cancelled():
                cancel_token.checkpoint()
            err = str(res.get("rec_error") or "winmm rec_start failed")
            self.last_audio_error = err
            # Never fall back to a dummy audio source when Windows itself confirmed the
            # microphone is missing, denied, or temporarily busy.
            exc = self._classify_wasapi_start_error(err)
            if reopen_cnt > 0:
                setattr(exc, "startup_reopen_count", reopen_cnt)
            raise exc

        with self._winmm_state_lock:
            if self._closed:
                raise RuntimeError(f"{type(self).__name__} is closed")
            if cancel_token is not None:
                cancel_token.checkpoint()
            p_gen = self._prepare_fallback_capture_locked(seq_id=seq_id)
        self._start_fallback_capture(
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
            if self._closed or (self._rec_session is not None and self._rec_session.writer is writer):
                return
        self._poison_and_reap_writer(writer)

    def stop_recording(
        self,
        *,
        drain: bool = True,
        _discard: bool = False,
        _expected_gen: int | None = None,
        _deadline: float | None = None,
    ) -> tuple[bytes, str]:
        with self._winmm_state_lock:
            if _expected_gen is not None and self._winmm_gen != _expected_gen:
                return b"", self._idle_audio_backend_name()
            stop_gen = self._winmm_gen
            self._winmm_gen += 1
            next_gen = self._winmm_gen
            sess, self._rec_session = self._rec_session, None
        self._stop_level_streamer()
        mode = sess.mode if sess is not None else ""
        drain_sec = self.cfg.audio.effective_tail_drain_sec(macos=False) if (drain and mode) else 0.0
        if sess is not None and (mode == "winmm" or sess.rpc_dispatched):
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
                rpc_kw: dict[str, Any] = {
                    "timeout_sec": self._rec_stop_timeout_sec,
                    "allow_retry": False,
                    "target_writer": sess.writer,
                }
                if _deadline is not None:
                    rpc_kw["deadline"] = _deadline
                res = self._shim_rpc(stop_req, **rpc_kw) or {}
                b64 = str(res.get("wav_b64") or "")
                wav = base64.b64decode(b64) if b64 else b""
                if not _discard and stop_gen > 0 and (wav or res.get("rec_gen") == stop_gen or res.get("rec_error")):
                    should_release = True
                rec_err = str(res.get("rec_error") or "").strip()
                self.last_audio_error = rec_err if rec_err else ("" if wav else "wasapi_empty_audio")
                return wav, "winmm"
            except _ShimWriteTimeout as wto:
                # Zero bytes entered stdin -> healthy Windows shim never received rec_stop and is
                # still recording stop_gen. Restore the full session (including buffered early
                # events) so a subsequent cancel_recording(), retry stop_recording(), or in-flight
                # start_recording() completion still targets the same writer and rec_gen.
                if wto.write_status == "not_sent":
                    with self._winmm_state_lock:
                        if not self._closed and self._winmm_gen == next_gen:
                            self._winmm_gen = stop_gen
                            self._rec_session = sess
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
                        writer=sess.writer,
                    )
        return self._stop_fallback_capture(drain_sec=drain_sec, next_gen=next_gen)

    def cancel_recording(self, *, deadline: float | None = None) -> None:
        self._stop_level_streamer()
        with self._winmm_state_lock:
            sess = self._rec_session
            is_winmm = sess is not None and (sess.mode == "winmm" or sess.rpc_dispatched)
            orig_gen = sess.gen if (sess is not None and (is_winmm or sess.starting)) else 0
            orig_writer = sess.writer if is_winmm else None
            expected_gen = (
                sess.gen
                if (
                    sess is not None
                    and (is_winmm or sess.starting or self._is_fallback_capture_mode_locked())
                )
                else None
            )
        try:
            stop_kw: dict[str, Any] = {
                "drain": False,
                "_discard": True,
                "_expected_gen": expected_gen,
            }
            if deadline is not None:
                stop_kw["_deadline"] = deadline
            self.stop_recording(**stop_kw)
        except _ShimWriteTimeout as wto:
            if wto.write_status != "not_sent":
                return
            reap_writer: Any = None
            with self._winmm_state_lock:
                if self._closed:
                    return
                cur = self._rec_session
                cur_writer = cur.writer if cur is not None else None
                if (
                    orig_gen > 0
                    and self._winmm_gen == orig_gen
                    and (orig_writer is None or cur_writer is orig_writer)
                ):
                    reap_writer = cur_writer if orig_writer is None else orig_writer
                    self._winmm_gen += 1
                    self._rec_session = None
                elif orig_writer is not None and cur_writer is not orig_writer:
                    reap_writer = orig_writer
            if reap_writer is not None:
                self._reap_unowned_writer(reap_writer)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Clipboard-protected delivery & SendInput paste choreography
    # ------------------------------------------------------------------

    def _idle_paste_hold_timeout_sec(self) -> float:
        return idle_paste_hold_timeout_sec(self.cfg)

    def _effective_paste_hold_timeout_sec(self) -> float:
        return effective_paste_hold_timeout_sec(self.cfg, self._paste_hold_timeout_sec)

    def _query_paste_foreground_window(self, *, deadline: float | None = None) -> ForegroundWindow:
        return self.get_foreground_window(deadline=deadline)

    def _dispatch_paste_rpc(
        self,
        req: dict[str, Any],
        timeout_sec: float = 5.0,
        *,
        deadline: float | None = None,
        raise_not_sent: bool = False,
    ) -> dict[str, Any]:
        tls = getattr(self, "_rpc_tls", None)
        if tls is not None:
            tls.last_sent_shim_id = 0
        return self._shim_rpc(
            req, timeout_sec=timeout_sec, allow_retry=False,
            deadline=deadline, raise_not_sent=raise_not_sent,
        ) or {}

    def _last_sent_paste_shim_id(self) -> int:
        tls = getattr(self, "_rpc_tls", None)
        sent_sid = int(getattr(tls, "last_sent_shim_id", 0) or 0) if tls is not None else 0
        return sent_sid or self.current_shim_instance_id()

    @staticmethod
    def _extract_fallback_receipt(
        res: Mapping[str, Any], sent_shim_id: int
    ) -> tuple[int | None, int, int | None, tuple[int, ...]]:
        cseq = parse_optional_int(res.get("clipboard_seq"))
        pseq = parse_optional_int(res.get("paste_shortcut_seq"))
        consumed = parse_consumed_fallback_ids(res.get("consumed_fallback_ids"))
        eff_cseq = cseq if (sent_shim_id > 0 and cseq is not None and cseq > 0) else None
        eff_sid = sent_shim_id if (sent_shim_id > 0 and (eff_cseq is not None or consumed)) else 0
        eff_pseq = pseq if (eff_cseq is not None and pseq is not None and pseq >= 0) else None
        return eff_cseq, eff_sid, eff_pseq, consumed

    def deliver_text(
        self,
        text: str,
        seq_id: int,
        target_hwnd: int = 0,
        *,
        origin_window: ForegroundWindow | None = None,
        suppress_beep: bool | Callable[[], bool] = False,
        is_cancelled: Callable[[], bool] | None = None,
        before_clipboard_write: Callable[[], None] | None = None,
        before_commit: Callable[[], bool] | None = None,
        same_window_verifier: Callable[[ForegroundWindow], bool] | None = None,
        clipboard_only: bool = False,
        deadline: float | None = None,
    ) -> PasteOutcome:
        eff_hwnd = target_hwnd or (origin_window.hwnd if origin_window is not None else 0)
        origin_proc = normalize_app_token(origin_window.process) if origin_window is not None else ""
        origin_pid = int(origin_window.pid) if (origin_window is not None and origin_window.pid > 0) else 0
        known_origin = (eff_hwnd > 0) or bool(origin_proc)
        expect_terminal = not known_origin
        paste_chord = resolve_windows_paste_chord(origin_proc) if origin_proc else "ctrl_v"
        cancelled_fn = lambda: bool(is_cancelled is not None and is_cancelled())
        committed = False
        raw_confirm_commit = make_once_commit_guard(cancelled_fn, before_commit)

        def _confirm_commit() -> bool:
            nonlocal committed
            ok = raw_confirm_commit()
            if ok:
                committed = True
            return ok

        def _compute_deadline_budget(dl: float) -> tuple[float, int]:
            rem_sec = float(dl) - time.monotonic()
            eff_to = min(5.0, rem_sec)
            nat_ms = min(
                3800, int((eff_to - WIN_DEFERRED_RPC_HEADROOM_SEC) * 1000)
            )
            return eff_to, nat_ms

        def _fallback_clipboard_via_shim(
            reason: str = "focus_changed",
            *,
            rpc_deadline: float | None = None,
            silent_focus_beep: bool = False,
            enforce_deadline: bool = False,
        ) -> PasteOutcome:
            if enforce_deadline and rpc_deadline is not None:
                _, pre_native_ms = _compute_deadline_budget(rpc_deadline)
                if pre_native_ms < WIN_DEFERRED_MIN_NATIVE_DEADLINE_MS:
                    return PasteOutcome(
                        False, False, "paste_deadline_exceeded", origin_proc, used_clipboard_paste=False
                    )
                try:
                    shim_ok = bool(self._ensure_shim(deadline=rpc_deadline))
                except Exception:
                    shim_ok = False
                if not shim_ok:
                    if (not committed) and cancelled_fn():
                        return PasteOutcome(False, False, "cancelled", "")
                    fail_rsn = (
                        "paste_deadline_exceeded"
                        if time.monotonic() >= float(rpc_deadline)
                        else "clipboard_failed"
                    )
                    return PasteOutcome(
                        False, False, fail_rsn, origin_proc, used_clipboard_paste=False
                    )
                if (not committed) and cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", "")
                _, post_native_ms = _compute_deadline_budget(rpc_deadline)
                if post_native_ms < WIN_DEFERRED_MIN_NATIVE_DEADLINE_MS:
                    return PasteOutcome(
                        False, False, "paste_deadline_exceeded", origin_proc, used_clipboard_paste=False
                    )
            if not _confirm_commit():
                return PasteOutcome(False, False, "cancelled", "")
            eff_timeout = 5.0
            native_deadline_ms = 3800
            if enforce_deadline and rpc_deadline is not None:
                eff_timeout, native_deadline_ms = _compute_deadline_budget(rpc_deadline)
                if native_deadline_ms < WIN_DEFERRED_MIN_NATIVE_DEADLINE_MS:
                    return PasteOutcome(
                        False,
                        False,
                        "paste_deadline_exceeded",
                        origin_proc,
                        used_clipboard_paste=False,
                    )
            fb_req: dict[str, Any] = {
                "cmd": "paste", "seq_id": seq_id, "text": text, "target_hwnd": eff_hwnd,
                "expect_terminal": expect_terminal, "expect_process": origin_proc,
                "paste_chord": paste_chord, "force_clipboard_only": True, "deadline_ms": native_deadline_ms,
            }
            if silent_focus_beep or bool(suppress_beep() if callable(suppress_beep) else suppress_beep):
                fb_req["suppress_beep"] = True
            tls = getattr(self, "_rpc_tls", None)
            if tls is not None:
                tls.last_sent_shim_id = 0
            try:
                res_fb = self._dispatch_paste_rpc(
                    fb_req, timeout_sec=eff_timeout, deadline=rpc_deadline, raise_not_sent=True
                )
            except (_ShimWriteTimeout, BrokenPipeError) as exc:
                if isinstance(exc, BrokenPipeError) or exc.write_status == "not_sent":
                    return PasteOutcome(
                        False, False, "paste_not_sent", origin_proc, used_clipboard_paste=False
                    )
                return PasteOutcome(False, False, "shim_paste_unconfirmed", origin_proc, used_clipboard_paste=False)
            except Exception:
                return PasteOutcome(False, False, "shim_paste_unconfirmed", origin_proc, used_clipboard_paste=False)
            if not isinstance(res_fb, dict) or res_fb.get("ok") is False or "error" in res_fb or "clipboard" not in res_fb:
                return PasteOutcome(False, False, "shim_paste_unconfirmed", origin_proc, used_clipboard_paste=False)
            clip_ok = bool(res_fb.get("clipboard"))
            fg_proc_fb = str(res_fb.get("fg_process") or "")
            fb_sid = self._last_sent_paste_shim_id()
            eff_cseq, eff_sid, eff_pseq, consumed = (
                self._extract_fallback_receipt(res_fb, fb_sid) if clip_ok else (None, 0, None, ())
            )
            return PasteOutcome(
                False, clip_ok, reason if clip_ok else str(res_fb.get("reason") or "clipboard_failed"),
                fg_proc_fb, used_clipboard_paste=False, clipboard_seq=eff_cseq,
                shim_instance_id=eff_sid, paste_shortcut_seq=eff_pseq, consumed_fallback_ids=consumed,
            )

        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", "")
        if clipboard_only and deadline is not None and time.monotonic() >= deadline:
            return PasteOutcome(
                False, False, "paste_deadline_exceeded", origin_proc, used_clipboard_paste=False
            )
        if before_clipboard_write is not None:
            before_clipboard_write()
        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", "")
        if clipboard_only:
            return _fallback_clipboard_via_shim(
                "clipboard_only",
                rpc_deadline=deadline,
                silent_focus_beep=True,
                enforce_deadline=(deadline is not None),
            )
        if origin_window is not None and origin_window.origin_drifted:
            return _fallback_clipboard_via_shim()
        is_term_guard_window, title_guards = _build_win_paste_title_guards(origin_window)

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
                    ks = self._dispatch_paste_rpc(
                        {"cmd": "key_state"},
                        timeout_sec=ks_timeout,
                        deadline=None if single_zero_probe else eff_hold_dl,
                    )
                except Exception:
                    ks_fb = _fallback_clipboard_via_shim(
                        "key_state_unavailable",
                        rpc_deadline=deadline_after(WIN_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic),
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
                        rpc_deadline=deadline_after(WIN_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic),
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
        work_deadline = deadline_after(WIN_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic)
        expect_desktop_title = ""
        if same_window_verifier is not None:
            post_fg: ForegroundWindow | None = None
            try:
                fg_dl = min(
                    work_deadline,
                    deadline_after(WIN_DELIVER_FG_RECHECK_BUDGET_SEC, clock=time.monotonic),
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
                post_fg = None
            if not verified:
                return _fallback_clipboard_via_shim(rpc_deadline=work_deadline)
            if (
                post_fg is not None
                and known_origin
                and not is_term_guard_window
                and not title_guards
                and ((eff_hwnd <= 0) or (post_fg.hwnd == eff_hwnd))
                and ((not origin_proc) or (normalize_app_token(post_fg.process) == origin_proc))
            ):
                expect_desktop_title = (post_fg.title or "").strip(_TITLE_ASCII_WS)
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
        if origin_pid > 0:
            req["expect_pid"] = origin_pid
        if title_guards:
            req.update(title_guards)
        elif expect_desktop_title:
            req["expect_desktop_title"] = expect_desktop_title
        if bool(suppress_beep() if callable(suppress_beep) else suppress_beep):
            req["suppress_beep"] = True
        tls = getattr(self, "_rpc_tls", None)
        if tls is not None:
            tls.last_sent_shim_id = 0
        try:
            res = self._dispatch_paste_rpc(req, timeout_sec=5.0, deadline=work_deadline, raise_not_sent=True)
        except (_ShimWriteTimeout, BrokenPipeError) as exc:
            if isinstance(exc, BrokenPipeError) or exc.write_status == "not_sent":
                # Confirmed zero bytes sent for paste RPC: safe to try one bounded clipboard-only fallback.
                ns_fb = _fallback_clipboard_via_shim("paste_not_sent", rpc_deadline=work_deadline)
                if ns_fb.clipboard:
                    return ns_fb
                return PasteOutcome(
                    False, False, "paste_not_sent" if ns_fb.reason == "shim_paste_unconfirmed" else ns_fb.reason,
                    origin_proc, used_clipboard_paste=False,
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
        if not pasted and (
            reason in ("send_input_failed", "send_input_partial")
            or "send_input_sent" in res
            or "send_input_expected" in res
        ):
            logger.warning(
                "win_shim SendInput incomplete: reason=%s chord=%s sent=%s/%s win32_err=%s fg=%s",
                redact_secrets(reason, self.env, cfg=self.cfg),
                paste_chord,
                res.get("send_input_sent"),
                res.get("send_input_expected"),
                res.get("send_input_err"),
                redact_secrets(fg_proc, self.env, cfg=self.cfg),
            )
        used_clip_paste = bool(pasted and clip_ok)
        if used_clip_paste:
            self._last_clipboard_paste_mono = time.monotonic()
        sent_sid = self._last_sent_paste_shim_id()
        eff_cseq, eff_sid, eff_pseq, consumed = (
            self._extract_fallback_receipt(res, sent_sid) if (not pasted and clip_ok) else (None, 0, None, ())
        )
        return PasteOutcome(
            pasted, clip_ok, reason, fg_proc, used_clipboard_paste=used_clip_paste,
            clipboard_seq=eff_cseq, shim_instance_id=eff_sid,
            paste_shortcut_seq=eff_pseq, consumed_fallback_ids=consumed,
        )

    deliver_text._accepts_deadline = True  # type: ignore[attr-defined]

    def deferred_paste_probe(
        self,
        shim_instance_id: int,
        *,
        want_hwnds: tuple[int, ...] | list[int] = (),
        timeout_sec: float = 0.5,
        cancel_token: CancelToken | None = None,
        **_: Any,
    ) -> DeferredProbeResult | None:
        hwnds = sorted({int(h) for h in want_hwnds if isinstance(h, int) and not isinstance(h, bool) and h > 0})
        res = self._shim_instance_rpc(
            shim_instance_id, {"cmd": "deferred_probe", "want_hwnds": hwnds},
            timeout_sec=max(0.1, float(timeout_sec)), cancel_token=cancel_token,
            transient_on_timeout=True,
        )
        return None if res is None else parse_deferred_probe_reply(res)

    def deferred_paste_deliver(
        self,
        text: str,
        origin_win: ForegroundWindow,
        *,
        seq_id: int,
        expected_fallback_id: int = 0,
        shim_instance_id: int = 0,
        expected_key_down_count: int | None = None,
        expected_paste_shortcut_seq: int | None = None,
        pre_commit_check: Callable[[], bool] | None = None,
        on_consumed_fallback_ids: Callable[[tuple[int, ...]], None] | None = None,
        on_detail: Callable[[str], None] | None = None,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
        **_: Any,
    ) -> tuple[str, bool]:
        def _note_detail(code: str) -> None:
            if code and on_detail is not None:
                try:
                    on_detail(code)
                except Exception:
                    pass

        if not text or (cancel_token is not None and cancel_token.is_cancelled()):
            _note_detail("empty_text" if not text else "pre_commit_aborted")
            return "aborted", False
        eff_fb_id = max(0, int(expected_fallback_id or 0))
        writer = self._get_live_writer_for_instance(shim_instance_id)
        if writer is None or extract_windows_title_anchor(origin_win.title) is None:
            _note_detail("shim_unavailable" if writer is None else "ineligible_target")
            return "aborted", False
        _, title_guards = _build_win_paste_title_guards(origin_win)
        if not title_guards:
            _note_detail("ineligible_target")
            return "aborted", False
        origin_proc = normalize_app_token(origin_win.process)
        max_dl = deadline_after(WIN_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic)
        eff_dl = max_dl if deadline is None else min(max_dl, float(deadline))
        if pre_commit_check is not None and not pre_commit_check():
            _note_detail("pre_commit_aborted")
            return "aborted", False
        # Compute RPC and native budgets strictly after pre_commit_check() returns,
        # immediately before _shim_rpc, so rpc_timeout - native_deadline_ms/1000 >= 0.30s.
        rem_now = eff_dl - time.monotonic()
        rpc_timeout = min(5.0, rem_now)
        native_deadline_ms = min(3800, int((rpc_timeout - WIN_DEFERRED_RPC_HEADROOM_SEC) * 1000))
        if (
            native_deadline_ms < WIN_DEFERRED_MIN_NATIVE_DEADLINE_MS
            or (cancel_token is not None and cancel_token.is_cancelled())
        ):
            _note_detail("deadline_exceeded" if native_deadline_ms < WIN_DEFERRED_MIN_NATIVE_DEADLINE_MS else "pre_commit_aborted")
            return "aborted", False
        req: dict[str, Any] = {
            "cmd": "paste", "seq_id": seq_id, "text": text,
            "target_hwnd": origin_win.hwnd, "expect_pid": origin_win.pid,
            "expect_terminal": False, "expect_process": origin_proc,
            "paste_chord": resolve_windows_paste_chord(origin_proc) if origin_proc else "ctrl_v",
            "no_fallback_write": True, "suppress_beep": True,
            "deadline_ms": native_deadline_ms,
            **title_guards,
        }
        if eff_fb_id > 0:
            req["clear_after_paste_if_fallback_id"] = eff_fb_id
        if expected_key_down_count is not None:
            req["expected_key_down_count"] = int(expected_key_down_count)
        if expected_paste_shortcut_seq is not None:
            req["expected_paste_shortcut_seq"] = int(expected_paste_shortcut_seq)
        try:
            res = self._shim_rpc(
                req, timeout_sec=rpc_timeout, allow_retry=False,
                target_writer=writer, deadline=eff_dl, cancel_token=cancel_token, raise_not_sent=True,
            )
        except _ShimWriteTimeout as exc:
            if exc.write_status == "not_sent":
                _note_detail("rpc_not_sent")
                return "retry_later", False
            _note_detail("rpc_partial_timeout")
            return "aborted", False
        except (OperationCancelled, BrokenPipeError, Exception):
            _note_detail("rpc_failed")
            return "aborted", False
        if not isinstance(res, dict) or res.get("ok") is False or "error" in res:
            _note_detail("shim_error")
            return "aborted", False
        consumed = parse_consumed_fallback_ids(res.get("consumed_fallback_ids"))
        if consumed and on_consumed_fallback_ids is not None:
            try:
                on_consumed_fallback_ids(consumed)
            except Exception:
                pass
        if bool(res.get("pasted")):
            self._last_clipboard_paste_mono = time.monotonic()
            return "pasted", True
        reason = str(res.get("reason") or "aborted")
        if reason == "paste_shortcut_activity":
            if eff_fb_id > 0 and eff_fb_id in consumed:
                _note_detail("consumed_fallback")
                return "aborted", False
            _note_detail("paste_shortcut_activity")
            return "retry_later", False
        if reason == "send_input_partial":
            self._last_clipboard_paste_mono = time.monotonic()
            _note_detail("send_input_partial")
            return "aborted", True
        if reason == "send_input_failed":
            sent_val = parse_optional_int(res.get("send_input_sent"))
            if sent_val is None or sent_val == 0:
                return "retry_backoff", False
            self._last_clipboard_paste_mono = time.monotonic()
            _note_detail("send_input_partial")
            return "aborted", True
        retry_reasons = (
            "focus_changed", "hotkey_held", "input_held", "key_activity",
            "unrestorable_snapshot", "clipboard_open_failed", "paste_deadline_exceeded",
            "clipboard_changed",
        )
        if reason in retry_reasons:
            _note_detail(reason)
            return "retry_later", False
        _note_detail("shim_rejected")
        return "aborted", False
