"""Core serial-pipelined two-stage state machine daemon for agent-voice-input."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
import datetime
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import sys
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

from . import __version__
from ._vendor.py_zerokit.file_lock import FileLock as _ZerokitFileLock
from .app_scope import (
    GHOSTTY_BUNDLE_ID,
    classify_window_category,
    is_remote_client_window,
    is_terminal_window,
    match_app_patterns,
)
from .asr_base import AsrError, BaseAsrProvider
from .asr_providers import create_asr_provider
from .audio_proc import (
    AudioGateResult,
    get_failed_audio_dir,
    process_wav,
    prune_failed_audio_dir,
    save_failed_audio,
    wait_recording_archives,
)
from .cancel import (
    CancelToken,
    OperationCancelled,
    deadline_after,
    sleep_cooperative as _sleep_cooperative,
    spawn_cancellable,
)
from .config import (
    Config,
    ConfigError,
    REFINER_PROVIDER_ALIASES,
    _chatgpt_oauth_locks_auto,
    build_codex_cli_audio_quota_estimate,
    ensure_secure_dir,
    explain_pipeline_selection,
    find_invalid_credential_reason,
    format_archive_status_dict,
    format_codex_cli_audio_quota_notice,
    format_pipeline_summary,
    compute_config_signature,
    get_runtime_dir,
    inspect_chatgpt_oauth_status,
    is_loopback_url,
    is_template_placeholder_value,
    needs_codex_cli_auto_probe,
    redact_secrets,
    resolve_config_source_path,
    resolve_credentials,
    resolve_oauth_auth_dir,
)
from .control_ipc import (
    CONTROL_REQUEST_MAX_BYTES,
    CONTROL_REQUEST_READ_TIMEOUT_SEC,
    COPY_LAST_IPC_TIMEOUT_SEC,
    DAEMON_CLOSE_BUDGET_SEC,
    DAEMON_LOG_FILENAME,
    DEFAULT_DAEMON_LOG_MAX_BYTES,
    DIAG_FILENAME,
    DIAG_MAX_BYTES,
    RECENT_RESULTS_MAXLEN,
    ControlAuthError,
    ControlServer,
    DaemonAlreadyRunningError,
    _has_window_fields,
    _is_control_peer_disconnected,
    _parse_optional_seq_id,
    _parse_optional_timeout_sec,
    _recv_control_request_line,
    _validate_unix_socket_path_length,
    _window_from_mapping,
    acquire_daemon_lock,
    append_diag_record,
    build_daemon_status_response,
    compute_package_build_id,
    control_endpoint_path,
    describe_daemon_drift,
    format_local_iso_ts,
    generate_utterance_id,
    merge_recent_results,
    probe_daemon_status,
    read_diag_history,
    release_daemon_lock,
    rotate_daemon_log_if_needed,
    send_control_command,
    send_control_reply,
    write_daemon_pid_file,
)
from .daemon_pipeline import (
    DEFAULT_PASTE_SETTLE_SEC,
    MAX_ASR_CHUNK_CONCURRENCY,
    MAX_PENDING_UTTERANCES,
    MAX_STAGE2_CONCURRENCY,
    PIPELINE_MAX_CONCURRENCY,
    PipelineResult,
    RecentDeliveryBuffer,
    _OriginWindowProbe,
    _Stage1State,
    _capture_grokbot_origin_selection,
    _derive_failed_label,
    _execute_audio_gate,
    _execute_stage1,
    _execute_stage2_refine,
    _existing_recoverable_retry_audio,
    _has_window_identity,
    _inline_hotwords_toast_hud_state,
    _should_emit_inline_hotwords_toast,
    _is_codex_cli_single_hop_asr,
    _is_local_cli_single_hop_asr,
    _is_single_hop_asr_provider,
    _make_desktop_same_window_verifier,
    _make_pipeline_result,
    _may_run_stage2_refiner,
    _maybe_spawn_utterance_archive,
    _raise_if_cancelled,
    _resolve_effective_ui_language,
    _resolve_pipeline_window_routing,
    _resolve_stage1_context,
    _transcribe_wav_chunks,
    _will_run_stage2_refiner,
    build_pipeline_summary,
    classify_capture_error,
    finalize_commit_slot_outcome,
    make_isolated_probe_tracker,
    run_pipeline_once,
    run_probe_route_request,
    run_selftest_wav_request,
    validate_selftest_wav_request,
)
from .deferred_paste import PendingDeliveryMailbox, extract_desktop_session_anchor
from .general_history import GeneralHistoryStore
from .general_history_store import GeneralHistoryPersistence, compute_receiver_fingerprint
from .hotwords import resolve_personal_hotwords_path
from .hotwords_budget import summarize_stage2_hotwords_budget
from .http_transport import evict_all_keepalive_connections
from .hud import (
    HudCall,
    LONG_DICTATION_COPY_LAST_HINT_DURATION_MS,
    LONG_DICTATION_COPY_LAST_HINT_MIN_SEC,
    MainHudState,
    RETRYABLE_FAILURE_HUD_STATES,
    TERMINAL_FAILURE_HUD_STATES,
    _classify_upstream_error,
    center_countdown_warn_sec,
    default_hud_duration_ms,
    derive_main_hud,
    extract_http_status_code,
    format_asr_error_hud_text,
    format_config_drift_hud_text,
    format_copied_hud_text,
    format_deferred_pasted_hud_text,
    format_done_copy_last_hint_hud_text,
    format_hud_text,
    format_initial_silence_hud_text,
    format_max_duration_warn_hud_text,
    format_missing_asr_key_hud_text,
    format_refiner_fallback_hud_text,
    format_single_hop_hud_text,
    format_starting_mic_hud_text,
    format_tap_mode_hint_hud_text,
    format_too_short_hud_text,
    hud_layer_for_state,
    is_center_hud_state,
    is_toast_hud_state,
    plan_main_hud_transition,
)
from .inline_hotwords import RecentUtteranceBuffer
from .llm_common import AsrResult
from .openai_oauth import (
    OAuthCancelledError,
    OAuthStorageError,
    maybe_keepalive_refresh,
    stat_signature as oauth_stat_signature,
)
from .platform_common import (
    ForegroundWindow,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteOutcome,
    _ShimWriteTimeout,
)
from .platform_linux import LinuxPlatform, validate_linux_desktop_session
from .platform_macos import MacOSPlatform
from .platform_windows import WindowsPlatform
from .platform_wsl import WslPlatform, is_wsl
from .refiner import PipelineSnapshot, create_refiner, resolve_pipeline_snapshot
from .refiner_codex_cli import (
    _CODEX_CLI_STATES,
    CodexRuntimeStatus,
    _codex_normalize_plan_type,
    _codex_preserves_bin,
)
from .refiner_core import BaseRefiner, NoopRefiner, RefinerResult, make_oauth_http_request_fn
from .session_ctx import SessionTracker
from .session_model import SessionSnapshot
from .session_registry import prune_stale_session_registry

_LOG_ROTATE_CHECK_INTERVAL_SEC: float = 60.0
_VALID_DAEMON_LOG_LEVELS: frozenset[str] = frozenset({"INFO", "WARNING", "ERROR", "CRITICAL"})
_DAEMON_LOG_CTRL_WS_RE = re.compile(r"[\r\n\t]+")
_DAEMON_LOG_CTRL_OTHER_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]+")
_DAEMON_LOG_BRIDGE_LOCK = threading.Lock()


class _DaemonStderrLogHandler(logging.Handler):
    """Handle-free bridge forwarding ``agent_voice_input.*`` logs to ``VoiceInputDaemon._log_line``.

    Deliberately keeps default ``createLock()`` (for ``logging.shutdown()`` compatibility) while
    overriding ``handle()`` to bypass ``with self.lock:`` (avoiding Python 3.13+ ``TypeError`` if
    lock were ``None`` and avoiding ``Handler.lock <-> _log_rotate_lock`` nesting). Serialization
    and re-entrancy protection are owned exclusively by ``_log_line`` under leaf ``_log_rotate_lock``.
    """

    def __init__(self, sink: Callable[[str, str], None]) -> None:
        super().__init__(level=logging.INFO)
        self._sink = sink

    def handle(self, record: logging.LogRecord) -> bool:
        rv = self.filter(record)
        if rv:
            self.emit(record)
        return bool(rv)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            try:
                msg = record.getMessage()
            except Exception:
                msg = "<malformed log record>"
            exc_info = record.exc_info
            if (
                isinstance(exc_info, tuple)
                and len(exc_info) >= 1
                and isinstance(exc_info[0], type)
            ):
                msg = f"{msg} [exc={exc_info[0].__name__}]"
            mod_name = str(record.name or "")
            if mod_name.startswith("agent_voice_input."):
                mod_name = mod_name[len("agent_voice_input."):]
            prefixed = (
                f"{mod_name}: {msg}"
                if mod_name and mod_name != "agent_voice_input"
                else msg
            )
            self._sink(record.levelname, prefixed)
        except Exception:
            # Never delegate to Handler.handleError(), which writes raw tracebacks to stderr.
            pass


def _attach_daemon_log_bridge(sink: Callable[[str, str], None]) -> Callable[[], None]:
    """Attach a single handle-free bridge on ``agent_voice_input`` and return an idempotent restore fn."""
    pkg_logger = logging.getLogger("agent_voice_input")
    with _DAEMON_LOG_BRIDGE_LOCK:
        if any(isinstance(h, _DaemonStderrLogHandler) for h in pkg_logger.handlers):
            return lambda: None
        prev_level = pkg_logger.level
        prev_propagate = pkg_logger.propagate
        handler = _DaemonStderrLogHandler(sink)
        pkg_logger.addHandler(handler)
        pkg_logger.setLevel(logging.INFO)
        pkg_logger.propagate = False
    restored = False

    def _restore() -> None:
        nonlocal restored
        with _DAEMON_LOG_BRIDGE_LOCK:
            if restored:
                return
            restored = True
            pkg_logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
            pkg_logger.setLevel(prev_level)
            pkg_logger.propagate = prev_propagate

    return _restore


_FAILED_PRUNE_CHECK_INTERVAL_SEC: float = 3600.0
_SHIM_RECOVERY_CHECK_INTERVAL_SEC: float = 30.0
_OAUTH_KEEPALIVE_CHECK_INTERVAL_SEC: float = 6 * 3600.0
_OAUTH_KEEPALIVE_TIMEOUT_SEC: float = 15.0
_STOP_NOT_SENT_CANCEL_BUDGET_SEC: float = 2.0
_CLOSE_JOIN_TIMEOUT_SEC: float = 3.0
_PLATFORM_CLOSE_RESERVE_SEC: float = 2.5
_OAUTH_SIG_NEEDS_CONVERGE: object = object()
_UNSET_OAUTH_SIG: object = object()
_CODEX_AUDIO_OAUTH_PAUSED_REASON: str = (
    "ChatGPT OAuth logged in; run 'agent-voice-input restart' to re-select pipeline"
)


class _UnavailableRefiner(BaseRefiner):
    """Fail-closed placeholder refiner when OAuth locks 'chatgpt' but config conflicts."""

    def __init__(
        self,
        provider_name: str,
        reason: str,
        *,
        status_category: str = "unavailable",
    ) -> None:
        self.provider_name = provider_name
        self.reason = reason
        self.status_category = status_category

    def refine(
        self,
        asr_input: AsrResult | str,
        *,
        session_key: str = "",
        tracker: SessionTracker | None = None,
        fallback_context: str = "",
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        mode: str = "agent",
        workspace_cwd: str = "",
        vocabulary_hints: str = "",
        unbound_prior_chunk: str = "",
        tail_vocabulary: str = "",
        recalled_vocabulary: str = "",
        general_history: Sequence[str] = (),
        general_history_eviction_epoch: int = 0,
        recent_utterances: Sequence[Any] = (),
        allow_fast: bool = True,
    ) -> RefinerResult:
        _ = (
            session_key,
            tracker,
            fallback_context,
            recent_utterances,
            allow_fast,
            is_cancelled,
            cancel_token,
            mode,
            workspace_cwd,
            vocabulary_hints,
            unbound_prior_chunk,
            tail_vocabulary,
            recalled_vocabulary,
            general_history,
            general_history_eviction_epoch,
        )
        text = asr_input.text.strip() if isinstance(asr_input, AsrResult) else str(asr_input).strip()
        return RefinerResult(
            text=text,
            provider=self.provider_name,
            model="",
            latency_ms=0,
            used_fallback="asr_draft",
            warning=self.reason,
        )


def create_platform(
    cfg: Config, *, env: Mapping[str, str] | None = None
) -> WslPlatform | WindowsPlatform | MacOSPlatform | LinuxPlatform:
    if sys.platform == "darwin":
        return MacOSPlatform(cfg, env=env)
    if sys.platform == "win32":
        return WindowsPlatform(cfg, env=env)
    if sys.platform == "linux":
        if is_wsl(env):
            return WslPlatform(cfg, env=env)
        sess = validate_linux_desktop_session(env)
        return LinuxPlatform(cfg, env=env, session=sess)
    raise RuntimeError(
        f"Unsupported platform {sys.platform!r} (supported local voice hosts: macOS, Windows, Windows+WSL2, native Linux desktop)"
    )


@dataclass(slots=True)
class _QueuedUtterance:
    seq_id: int
    raw_wav: bytes
    audio_source: str
    origin_win: ForegroundWindow
    no_paste: bool = False
    silent_hud: bool = False
    recorder_lost: bool = False
    recovery_count: int = 0
    recovery_gap_ms: int = 0
    audio_error: str = ""
    enqueued_ts: float = field(default_factory=time.monotonic)
    cancel_token: CancelToken = field(default_factory=CancelToken)
    stash_lock: threading.Lock = field(default_factory=threading.Lock)
    stashed_done: bool = False
    saved_audio: str = ""
    origin_probe: _OriginWindowProbe | None = None
    origin_cancel_token: CancelToken | None = None
    origin_shim_instance_id: int = 0
    stage: str = "recognizing"
    claimed: bool = False
    commit_done: bool = False
    outcome_claimed: bool = False
    finalize_done: bool = False
    st: _Stage1State | None = None
    root_abort_id: int = 0
    wake_abort_id: int = 0
    deferred_armed: bool = False
    rec_start_ms: int | None = None
    startup_first_byte_ms: int | None = None
    startup_deadzone_ms: int | None = None
    startup_nonzero_timeout: bool = False
    startup_reopen_count: int = 0


class _StartupCancelWaiter:
    """Single-shot reply box for a caller that won zero-I/O startup cancellation."""

    __slots__ = (
        "silent_hud",
        "show_cancelled_toast",
        "is_ptt_cancel",
        "arrival_ts",
        "conn",
        "done_evt",
        "result",
        "_lock",
        "_replied",
    )

    def __init__(
        self,
        *,
        silent_hud: bool = False,
        show_cancelled_toast: bool = True,
        is_ptt_cancel: bool = False,
        arrival_ts: float | None = None,
        conn: socket.socket | None = None,
        sync: bool = False,
    ) -> None:
        self.silent_hud = silent_hud
        self.show_cancelled_toast = show_cancelled_toast
        self.is_ptt_cancel = is_ptt_cancel
        self.arrival_ts = arrival_ts
        self.conn = conn
        self.done_evt: threading.Event | None = threading.Event() if sync else None
        self.result: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._replied = False

    def resolve(
        self,
        resp: dict[str, Any],
        send_fn: Callable[[socket.socket, Mapping[str, Any]], None],
    ) -> None:
        with self._lock:
            if self._replied:
                return
            self._replied = True
            self.result = resp
            conn = self.conn
            self.conn = None
            ev = self.done_evt
        if conn is not None:
            try:
                send_fn(conn, resp)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
        if ev is not None:
            ev.set()


@dataclass(slots=True, eq=False)
class _StartupSession:
    seq_id: int
    startup_tok: CancelToken
    silent_hud: bool
    trigger_action: str = ""
    shim_instance_id: int = 0
    arrival_ts: float = 0.0
    cancel_winner: _StartupCancelWaiter | None = None


@dataclass(slots=True, eq=False)
class _CaptureCommand:
    kind: str  # "trigger" | "cancel" | "recorder_lost" | "shim_disconnected" | "control_ipc"
    payload: dict[str, Any]
    conn: socket.socket | None = None
    done_evt: threading.Event | None = None
    result: dict[str, Any] | None = None
    exc: Exception | None = None


class VoiceInputDaemon:
    MAX_PENDING_UTTERANCES: int = MAX_PENDING_UTTERANCES
    PIPELINE_MAX_CONCURRENCY: int = PIPELINE_MAX_CONCURRENCY
    MAX_STAGE2_CONCURRENCY: int = MAX_STAGE2_CONCURRENCY
    _origin_resolve_timeout_sec: float = 4.0
    _STARTUP_HUD_DELAY_SEC: float = 1.2
    _CTRL_TRIGGER_QUEUE_MAXLEN: int = 32
    _IDLE_HOLD_HINT_COOLDOWN_SEC: float = 60.0
    _IDLE_HOLD_HINT_MAX_COUNT: int = 3

    def __init__(
        self,
        cfg: Config,
        *,
        env: Mapping[str, str] | None = None,
        runtime_dir: Path | None = None,
        platform: Any = None,
        asr_provider: BaseAsrProvider | None = None,
        refiner: BaseRefiner | None = None,
        tracker: SessionTracker | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        paste_settle_sec: float | None = None,
        log_max_bytes: int = DEFAULT_DAEMON_LOG_MAX_BYTES,
        config_sig: str | None = None,
        config_path: str | None = None,
        general_history: GeneralHistoryStore | None = None,
    ) -> None:
        self.cfg, self.env = cfg, dict(os.environ if env is None else env)
        self.config_sig: str = (
            config_sig
            if config_sig is not None
            else compute_config_signature(cfg.config_path or None, self.env)
        )
        self.config_path: str = (
            config_path
            if config_path is not None
            else resolve_config_source_path(cfg.config_path or None, self.env)
        )
        self.creds = resolve_credentials(cfg, self.env)
        self.runtime_dir = ensure_secure_dir(runtime_dir or get_runtime_dir(self.env, create=True))
        self.platform = platform or create_platform(cfg, env=self.env)
        if tracker is None:
            self.tracker = SessionTracker(
                env=self.env,
                runtime_dir=self.runtime_dir,
                remote_cfg=cfg.remote,
                context_max_chars=cfg.refiner.context_max_chars,
                cold_start_fallback=cfg.refiner.cold_start_fallback,
            )
        else:
            self.tracker = tracker
            if hasattr(tracker, "cold_start_fallback"):
                tracker.cold_start_fallback = cfg.refiner.cold_start_fallback
            if (cfg_rem := getattr(tracker, "configure_remote", None)) is not None:
                if cfg.remote.enabled:
                    cfg_rem(
                        cfg.remote,
                        runtime_dir=self.runtime_dir,
                        context_max_chars=cfg.refiner.context_max_chars,
                    )
                elif cfg.refiner.context_max_chars != getattr(tracker, "context_max_chars", cfg.refiner.context_max_chars):
                    tracker.context_max_chars = max(0, int(cfg.refiner.context_max_chars))
        self._owns_general_history: bool = general_history is None
        self._recent_utterances: RecentUtteranceBuffer = RecentUtteranceBuffer()
        self.general_history: GeneralHistoryStore | None = (
            general_history
            if general_history is not None
            else (
                GeneralHistoryStore(cfg.refiner.general_history)
                if cfg.refiner.general_history.enabled
                else None
            )
        )
        ref_env: Mapping[str, str] | None = self.env if env is not None else None
        self._refiner_env = ref_env
        self._owns_refiner: bool = refiner is None
        raw_ref_cfg = (cfg.refiner.provider or "auto").strip().lower()
        explicit_local_cli_asr = cfg.asr.canonical_provider() in ("codex-cli", "agy")
        codex_auto_audio_candidate = (
            cfg.asr.canonical_provider() == "auto" and raw_ref_cfg == "codex-cli"
        )
        self._oauth_hot_reload_enabled: bool = (
            self._owns_refiner
            and not explicit_local_cli_asr
            and raw_ref_cfg in ("auto", "chatgpt", "codex")
        )
        self._oauth_auth_dir: Path | None = resolve_oauth_auth_dir(ref_env)
        self._oauth_reload_lock = threading.Lock()
        self._oauth_keepalive_lock = threading.Lock()
        self._last_oauth_keepalive_check: float = -1e9
        self._keepalive_thread: threading.Thread | None = None
        self._oauth_stat_sig: tuple[int, ...] | object | None = _UNSET_OAUTH_SIG
        init_oauth_st: dict[str, Any] | None = None
        init_oauth_snap: tuple[str, str, str, bool, bool, bool] | None = None
        init_pipe_snap: PipelineSnapshot | None = None
        self._oauth_snapshot: tuple[str, str, str, bool, bool, bool] | None = None
        self._general_history_identity_mismatch: bool = False
        self.build_id: str = compute_package_build_id()
        need_oauth_inspect = self._oauth_auth_dir is not None and (
            self._oauth_hot_reload_enabled
            or raw_ref_cfg in ("auto", "chatgpt", "codex")
            or codex_auto_audio_candidate
        )
        if not self._owns_refiner:
            if need_oauth_inspect:
                init_oauth_st, init_oauth_snap = self._inspect_oauth_state()
            init_pipe_snap = resolve_pipeline_snapshot(
                cfg, self.creds, ref_env, oauth_status=init_oauth_st
            )
            self.resolved_refiner_provider = init_pipe_snap.provider
            self.refiner = refiner  # type: ignore[assignment]
            if self.resolved_refiner_provider == "chatgpt":
                self._oauth_snapshot = init_oauth_snap
        else:
            init_drifted = False
            drift_reason = ""
            init_unavail_status_cat = "unavailable"
            built_refiner: BaseRefiner | None = None
            for attempt in range(2):
                candidate: BaseRefiner | None = None
                try:
                    if (
                        (self._oauth_hot_reload_enabled or codex_auto_audio_candidate)
                        and self._oauth_auth_dir is not None
                    ):
                        self._oauth_stat_sig = oauth_stat_signature(self._oauth_auth_dir)
                    if need_oauth_inspect:
                        init_oauth_st, init_oauth_snap = self._inspect_oauth_state()
                    self._oauth_snapshot = (
                        init_oauth_snap if self._oauth_hot_reload_enabled else None
                    )
                    init_pipe_snap = resolve_pipeline_snapshot(
                        cfg, self.creds, ref_env, oauth_status=init_oauth_st
                    )
                    self.resolved_refiner_provider = init_pipe_snap.provider
                    if self.resolved_refiner_provider == "chatgpt" and self._oauth_snapshot is None:
                        self._oauth_snapshot = init_oauth_snap
                    bypass_for_local_cli_audio = _is_local_cli_single_hop_asr(
                        cfg, asr_provider, resolved_asr_provider=init_pipe_snap.asr_provider
                    )
                    if bypass_for_local_cli_audio:
                        candidate = NoopRefiner()
                    else:
                        candidate = create_refiner(
                            cfg,
                            self.creds,
                            env=ref_env,
                            runtime_dir=self.runtime_dir,
                            resolved_provider=self.resolved_refiner_provider,
                        )
                    if (
                        not bypass_for_local_cli_audio
                        and self._oauth_auth_dir is not None
                        and init_oauth_snap is not None
                        and (
                            self._oauth_hot_reload_enabled
                            or self.resolved_refiner_provider == "chatgpt"
                        )
                    ):
                        try:
                            _, post_snap = self._inspect_oauth_state()
                            attempt_drifted = post_snap != init_oauth_snap
                        except Exception as post_exc:
                            attempt_drifted = True
                            drift_reason = self._redact(post_exc)
                        if attempt_drifted:
                            self._safe_close_refiner_obj(candidate)
                            candidate = None
                            init_drifted = True
                            if attempt == 0:
                                continue
                            if not drift_reason:
                                drift_reason = (
                                    "ChatGPT OAuth state changed during refiner initialization; "
                                    "falling back to ASR draft until state stabilizes"
                                )
                            break
                    built_refiner = candidate
                    init_drifted = False
                    break
                except Exception as exc:
                    if candidate is not None:
                        self._safe_close_refiner_obj(candidate)
                    if attempt == 0 and not init_drifted:
                        raise
                    init_drifted = True
                    drift_reason = self._redact(exc)
                    if isinstance(exc, ConfigError):
                        init_unavail_status_cat = "config_conflict"
                    break
            if init_drifted or built_refiner is None:
                self._general_history_identity_mismatch = True
                self._oauth_stat_sig = _OAUTH_SIG_NEEDS_CONVERGE
                self._oauth_snapshot = None
                self.resolved_refiner_provider = "chatgpt"
                self.refiner = _UnavailableRefiner(
                    "chatgpt",
                    drift_reason
                    or "ChatGPT OAuth state changed during refiner initialization",
                    status_category=init_unavail_status_cat,
                )
            else:
                self.refiner = built_refiner
        self.asr_provider = asr_provider or create_asr_provider(
            cfg,
            self.creds,
            env=self.env,
            runtime_dir=self.runtime_dir,
            resolved_provider=(init_pipe_snap.asr_provider if init_pipe_snap is not None else None),
        )
        if (
            not self._oauth_hot_reload_enabled
            and self._oauth_auth_dir is not None
            and self.cfg.asr.canonical_provider() == "auto"
            and self._is_codex_cli_single_hop_asr()
        ):
            self._oauth_hot_reload_enabled = True
            if self._oauth_stat_sig is _UNSET_OAUTH_SIG:
                self._oauth_stat_sig = _OAUTH_SIG_NEEDS_CONVERGE
            if self._oauth_snapshot is None and init_oauth_snap is not None:
                self._oauth_snapshot = init_oauth_snap
        if (
            self._owns_refiner
            and not isinstance(self.refiner, _UnavailableRefiner)
            and not self._is_local_cli_single_hop_asr()
        ):
            actual_prov = self._actual_refiner_provider(self.refiner)
            if actual_prov and actual_prov != self.resolved_refiner_provider:
                self.resolved_refiner_provider = actual_prov
                self._general_history_identity_mismatch = True
        self._history_persistence = GeneralHistoryPersistence(
            env=self.env,
            log_fn=self._log_info,
        )
        self._general_history_gen: int = 0
        self._general_history_flushed: bool = False
        self._recent_receiver_identity: tuple[str, str, str] = (
            self._compute_recent_receiver_identity_locked()
        )
        self._general_history_fingerprint: str = self._compute_general_history_fingerprint_locked()
        if isinstance(self.refiner, _UnavailableRefiner):
            asr_pipe = explain_pipeline_selection(
                cfg,
                self.creds,
                ref_env,
                oauth_status={},
                resolved_asr_provider=(init_pipe_snap.asr_provider if init_pipe_snap is not None else None),
                resolved_refiner_provider="off",
            )["asr"]
            self.active_pipeline: dict[str, Any] = self._pipeline_for_unavailable_refiner(
                self.refiner,
                asr_pipe=asr_pipe,
            )
        else:
            assert init_pipe_snap is not None
            self.active_pipeline = init_pipe_snap.explain(
                cfg,
                ref_env,
                resolved_provider=self.resolved_refiner_provider,
            )
            self.active_pipeline["refiner"]["provider"] = self.resolved_refiner_provider
        if (actual_asr := str(getattr(self.asr_provider, "provider_name", "") or "").strip()):
            self.active_pipeline["asr"]["provider"] = actual_asr
        self._asr_key_ready: bool = True if asr_provider is not None else self._compute_asr_key_ready()
        if asr_provider is None and not self._asr_key_ready:
            self.active_pipeline["asr"]["ready"] = False
        self._codex_audio_paused_by_oauth: bool = False
        self._idle_hold_hint_count: int = 0
        self._last_idle_hold_hint_ts: float = -1e9
        self.clock_fn, self.sleep_fn = clock_fn, sleep_fn
        if paste_settle_sec is None:
            raw_plat_settle = getattr(self.platform, "clipboard_paste_settle_sec", None)
            eff_settle = (
                float(raw_plat_settle)
                if isinstance(raw_plat_settle, (int, float)) and not isinstance(raw_plat_settle, bool)
                else DEFAULT_PASTE_SETTLE_SEC
            )
        else:
            eff_settle = float(paste_settle_sec)
        self._paste_settle_sec = max(0.0, eff_settle)
        # Strict global lock hierarchy:
        # _oauth_reload_lock / _deliver_lock -> _hud_lock (H) -> _lock / _commit_cv / _capture_cv (L) -> Leaf locks
        # (_oauth_keepalive_lock is acquired sequentially and never nested with _lock)
        self._hud_lock = threading.Lock()
        self._lock = threading.Lock()
        self._attach_codex_cli_status_listener(self.refiner)
        self._attach_codex_cli_asr_status_listener(self.asr_provider)
        self._stage1_active: bool = False
        self._stop_evt = threading.Event()
        self._shutdown_urgent_evt = threading.Event()
        self._root_cancel_token = CancelToken()
        self._close_deadline: float | None = None
        self._commit_cv = threading.Condition(self._lock)
        self._queue_cv = self._commit_cv
        self._capture_cv = threading.Condition(self._lock)
        self._capture_q: deque[_CaptureCommand] = deque()
        self._capture_thread: threading.Thread | None = None
        self._capture_phase: str = "idle"  # "idle" | "starting" | "live" | "stopping"
        self._startup_session: _StartupSession | None = None
        self._startup_hud_shown: bool = False
        self._startup_hud_text: str = ""
        self._startup_hud_timer: threading.Timer | None = None
        self._origin_probe: _OriginWindowProbe | None = None
        self._origin_cancel_token: CancelToken | None = None
        self.state, self.seq_id, self._last_trigger_ts = "idle", 0, -1e9
        self._rec_seq_id: int = 0
        self._recording_active: bool = False
        self._recording_seq_id: int = -1
        self._recording_trigger_action: str = ""
        self._recording_shim_id: int = 0
        self._recording_origin_shim_id: int = 0
        self._stopping_capture: bool = False
        self._stopping_silent_hud: bool = False
        self._pipeline_tasks: deque[_QueuedUtterance] = deque()
        self._pipeline_workers: list[threading.Thread | None] = [None] * max(1, int(self.PIPELINE_MAX_CONCURRENCY))
        self._active_workers: int = 0
        self._clipboard_busy_until: float = -1e9
        self._last_main_hud: MainHudState = MainHudState()
        self._initial_silence_toast_seq: int | None = None
        self._max_dur_warn_toast_seq: int | None = None
        self._active_center_toast_until: float = 0.0
        self._active_terminal_failure_until: float = 0.0
        self._active_standalone_alert_until: float = 0.0
        self._origin_win, self.last_result, self._srv_sock = ForegroundWindow(), {}, None
        self._ctrl_server: ControlServer | None = None
        self._last_visible_result_seq: int = 0
        self.recent_results: deque[dict[str, Any]] = deque(maxlen=RECENT_RESULTS_MAXLEN)
        self._recent_deliveries: RecentDeliveryBuffer = RecentDeliveryBuffer()
        self._long_dictation_copy_last_hint_shown: bool = False
        self._cur_no_paste, self._cur_silent_hud, self._cur_loopback = False, False, False
        self._rec_recovery_count, self._rec_recovery_gap_ms = 0, 0
        self._rec_start_ms: int | None = None
        self._rec_startup_first_byte_ms: int | None = None
        self._rec_startup_deadzone_ms: int | None = None
        self._rec_startup_nonzero_timeout: bool = False
        self._rec_startup_reopen_count: int = 0
        self._pending_recovery_toast_seq: int = -1
        self._pending_initial_silence_seq: int = -1
        self._pending_initial_silence_state: str = ""
        self._recorder_lost_seq, self._recorder_lost_ts, self._recorder_lost_stop_absorbed = -1, -1e9, False
        self._recorder_lost_start_ts: float = -1e9
        self._auto_stop_seq, self._auto_stop_ts, self._auto_stop_absorbed = -1, -1e9, False
        self._auto_stop_start_ts: float = -1e9
        self._max_dur_timer: threading.Timer | None = None
        self._max_dur_warn_timer: threading.Timer | None = None
        self._archive_threads: set[threading.Thread] = set()
        self._deliver_lock = threading.Lock()
        plat_cls = type(self.platform).__name__
        plat_kind = str(
            getattr(self.platform, "_deferred_platform_kind", "")
            or ("macos" if plat_cls == "MacOSPlatform" else ("windows" if plat_cls in ("WindowsPlatform", "WslPlatform", "WinShimPlatformBase") else ""))
        ).strip().lower()
        self._deferred_paste = PendingDeliveryMailbox(
            platform_kind=plat_kind, deliver_lock=self._deliver_lock,
            probe_fn=lambda sid, **kw: fn(sid, **kw) if callable(fn := getattr(self.platform, "deferred_paste_probe", None)) else None,
            deliver_fn=lambda txt, win, **kw: fn(txt, win, **kw) if callable(fn := getattr(self.platform, "deferred_paste_deliver", None)) else ("aborted", False),
            is_paused_fn=self._is_recording_or_stopping, clipboard_busy_until_fn=self._get_clipboard_busy_until,
            root_cancel_token=self._root_cancel_token, on_pasted_locked=self._on_deferred_pasted_locked,
            on_clipboard_busy_locked=self._mark_clipboard_busy_locked,
            on_pasted_after=self._on_deferred_pasted_after, log_fn=self._log_info, clock_fn=self.clock_fn,
        )
        self._selftest_lock = threading.Lock()
        self._copy_last_lock = threading.Lock()
        self._probe_sem = threading.BoundedSemaphore(4)
        self._control_threads: set[threading.Thread] = set()
        self._control_cancel_tokens: set[CancelToken] = set()
        self._refiner_users: int = 0
        self._refiner_instance_users: dict[int, int] = {}
        self._retiring_refiners: dict[int, BaseRefiner] = {}
        self._asr_users: int = 0
        self._tracker_users: int = 0
        self._deferred_close_refiner: bool = False
        self._deferred_close_asr: bool = False
        self._deferred_close_tracker: bool = False
        self._refiner_closed: bool = False
        self._asr_closed: bool = False
        self._tracker_closed: bool = False
        self._lock_fd: _ZerokitFileLock | None = None
        self._owns_runtime_files: bool = False
        self._log_max_bytes: int = max(0, int(log_max_bytes))
        self._log_rotate_lock = threading.Lock()
        self._log_local = threading.local()
        self._last_log_rotate_check: float = -1e9
        self._failed_prune_lock = threading.Lock()
        self._last_failed_prune_check: float = -1e9
        self._last_shim_recovery_check: float = -1e9
        if (setter := getattr(self.platform, "set_recorder_lost_callback", None)) is not None:
            setter(self._on_recorder_lost_async)
        if (rec_setter := getattr(self.platform, "set_recorder_recovered_callback", None)) is not None:
            rec_setter(self._on_recorder_recovered)
        if (sil_setter := getattr(self.platform, "set_silence_alert_callback", None)) is not None:
            sil_setter(self._on_initial_silence_state)
        if (max_dur_setter := getattr(self.platform, "set_max_duration_callback", None)) is not None:
            max_dur_setter(self._on_max_duration_timeout_async)
        try:
            prune_stale_session_registry(self.runtime_dir, proc_root=self.tracker.proc_root)
        except Exception:
            pass
        self._maybe_prune_failed_audio(force=True)

    @property
    def lock_path(self) -> Path: return self.runtime_dir / "daemon.lock"
    @property
    def pid_path(self) -> Path: return self.runtime_dir / "daemon.pid"
    @property
    def sock_path(self) -> Path: return self.runtime_dir / "control.sock"
    @property
    def control_endpoint_path(self) -> Path: return control_endpoint_path(self.runtime_dir)
    @property
    def diag_path(self) -> Path: return self.runtime_dir / DIAG_FILENAME
    @property
    def log_path(self) -> Path: return self.runtime_dir / DAEMON_LOG_FILENAME

    def _maybe_rotate_daemon_log_locked(self, *, force: bool = False) -> bool:
        # Hold _log_rotate_lock; NEVER call logging inside.
        if self._log_max_bytes <= 0:
            return False
        now = self.clock_fn()
        if not force and (now - self._last_log_rotate_check) < _LOG_ROTATE_CHECK_INTERVAL_SEC:
            return False
        self._last_log_rotate_check = now
        return rotate_daemon_log_if_needed(self.log_path, max_bytes=self._log_max_bytes)

    def _maybe_rotate_daemon_log(self, *, force: bool = False) -> bool:
        if self._log_max_bytes <= 0:
            return False
        with self._log_rotate_lock:
            return self._maybe_rotate_daemon_log_locked(force=force)

    def _maybe_prune_failed_audio(self, *, force: bool = False) -> bool:
        now = self.clock_fn()
        with self._failed_prune_lock:
            if not force and (now - self._last_failed_prune_check) < _FAILED_PRUNE_CHECK_INTERVAL_SEC:
                return False
            self._last_failed_prune_check = now
        try:
            prune_failed_audio_dir(get_failed_audio_dir(self.runtime_dir, create=False))
            return True
        except Exception:
            return False

    def _maybe_recover_shim(self, *, force: bool = False) -> bool:
        """Periodically re-arm native shim respawn when burst retries have been exhausted."""
        if self._stop_evt.is_set():
            return False
        now = self.clock_fn()
        if not force and (now - self._last_shim_recovery_check) < _SHIM_RECOVERY_CHECK_INTERVAL_SEC:
            return False
        self._last_shim_recovery_check = now
        schedule_fn = getattr(self.platform, "_schedule_respawn_if_needed", None)
        if schedule_fn is None:
            return False
        if self.platform.is_shim_ok() or getattr(self.platform, "_shim_disabled", False):
            return False
        try:
            schedule_fn()
            return True
        except Exception:
            return False

    @staticmethod
    def _oauth_snapshot_from_status(
        st: Mapping[str, Any],
    ) -> tuple[str, str, str, bool, bool, bool]:
        return (
            str(st.get("active_profile") or ""),
            str(st.get("account_sub") or ""),
            str(st.get("status") or "not_configured"),
            bool(st.get("has_required_scope")),
            bool(st.get("permissions_ok", True)),
            bool(st.get("storage_error")),
        )

    def _inspect_oauth_state(
        self,
    ) -> tuple[dict[str, Any], tuple[str, str, str, bool, bool, bool]]:
        st = inspect_chatgpt_oauth_status(self._refiner_env)
        return st, self._oauth_snapshot_from_status(st)

    def _is_codex_cli_single_hop_asr(self) -> bool:
        return _is_codex_cli_single_hop_asr(self.cfg, self.asr_provider)

    def _is_local_cli_single_hop_asr(self) -> bool:
        return _is_local_cli_single_hop_asr(self.cfg, self.asr_provider)

    def _attach_codex_cli_status_listener(self, refiner: BaseRefiner | None) -> None:
        setter = getattr(refiner, "set_runtime_status_listener", None)
        if callable(setter):
            setter(lambda _st, r=refiner: self._sync_codex_cli_pipeline_status(r))

    def _attach_codex_cli_asr_status_listener(self, asr_provider: BaseAsrProvider | None) -> None:
        setter = getattr(asr_provider, "set_runtime_status_listener", None)
        if callable(setter):
            setter(lambda _st, a=asr_provider: self._sync_codex_cli_asr_pipeline_status(a))

    def _sync_codex_cli_stage_status(self, target: Any, *, stage: str) -> None:
        """Bidirectionally sync ``active_pipeline[stage]`` and ``summary`` from a codex-cli ``runtime_status()``."""
        runtime_status_fn = getattr(target, "runtime_status", None)
        if not callable(runtime_status_fn):
            return
        with self._lock:
            if stage == "asr" and self._codex_audio_paused_by_oauth:
                return
            expected_obj = self.asr_provider if stage == "asr" else self.refiner
            if expected_obj is not target or not isinstance(self.active_pipeline, dict):
                return
            info = self.active_pipeline.get(stage)
            if (
                not isinstance(info, Mapping)
                or info.get("provider") != "codex-cli"
                or (stage == "refiner" and bool(info.get("bypassed")))
            ):
                return
            rt = runtime_status_fn()
            if not isinstance(rt, CodexRuntimeStatus):
                return
            cur_ready = bool(info.get("ready"))
            cur_state = str(info.get("codex_cli_state") or "").strip().lower()
            cur_cat = str(info.get("status_category") or "").strip().lower()
            cur_model = str(info.get("model") or "").strip()
            cur_reason = str(info.get("reason") or "")
            cur_plan_type = _codex_normalize_plan_type(info.get("plan_type"))
            cur_fast = info.get("fast")
            cur_bin = str(info.get("codex_cli_bin") or "").strip()

            new_ready = bool(rt.ready)
            new_state = (
                rt.state
                if rt.state in _CODEX_CLI_STATES
                else ("chatgpt" if new_ready else "error")
            )
            new_cat = "" if new_ready else (rt.status_category or "").strip().lower()
            new_model = (rt.model or "").strip() or cur_model
            new_plan_type = _codex_normalize_plan_type(rt.plan_type)
            new_fast = self.cfg.refiner.fast is True
            rt_bin = self._redact_str(rt.codex_bin).strip() if rt.codex_bin else ""
            if rt_bin:
                new_bin = rt_bin
            elif _codex_preserves_bin(new_ready, new_state, new_cat):
                new_bin = cur_bin
            else:
                new_bin = ""
            label = "codex-cli audio" if stage == "asr" else "codex-cli"
            if new_ready:
                if not cur_ready or cur_state != "chatgpt" or cur_cat:
                    new_reason = f"{label} ready (verified via app-server handshake)"
                elif cur_bin and new_bin and new_bin != cur_bin and cur_bin in cur_reason:
                    new_reason = cur_reason.replace(cur_bin, new_bin)
                else:
                    new_reason = cur_reason
            else:
                safe_reason = self._redact_str(rt.reason).strip()
                new_reason = safe_reason or f"{label} runtime failure ({new_cat or new_state})"

            if (
                cur_ready == new_ready
                and cur_state == new_state
                and cur_cat == new_cat
                and new_model == cur_model
                and cur_reason == new_reason
                and cur_plan_type == new_plan_type
                and cur_fast is new_fast
                and cur_bin == new_bin
            ):
                return

            updated = dict(info)
            updated["ready"] = new_ready
            updated["codex_cli_state"] = new_state
            updated["status_category"] = new_cat
            if new_model:
                updated["model"] = new_model
            updated["reason"] = new_reason
            if new_plan_type:
                updated["plan_type"] = new_plan_type
            else:
                updated.pop("plan_type", None)
            if new_bin:
                updated["codex_cli_bin"] = new_bin
            else:
                updated.pop("codex_cli_bin", None)
            updated["fast"] = new_fast
            if stage == "asr":
                updated["quota_estimate"] = build_codex_cli_audio_quota_estimate(new_plan_type)
            other_key = "refiner" if stage == "asr" else "asr"
            other_info = self.active_pipeline.get(other_key)
            new_pipeline = {**self.active_pipeline, stage: updated}
            if isinstance(other_info, Mapping):
                new_pipeline["summary"] = (
                    format_pipeline_summary(updated, other_info)
                    if stage == "asr"
                    else format_pipeline_summary(other_info, updated)
                )
            self.active_pipeline = new_pipeline

    def _sync_codex_cli_asr_pipeline_status(self, asr_provider: BaseAsrProvider) -> None:
        """Bidirectionally sync ``active_pipeline['asr']`` and ``summary`` from ``CodexCliAudioProvider.runtime_status()``."""
        self._sync_codex_cli_stage_status(asr_provider, stage="asr")

    def _sync_codex_cli_pipeline_status(self, refiner: BaseRefiner) -> None:
        """Bidirectionally sync ``active_pipeline['refiner']`` and ``summary`` from ``CodexCliRefiner.runtime_status()``."""
        self._sync_codex_cli_stage_status(refiner, stage="refiner")

    @staticmethod
    def _actual_refiner_provider(ref: BaseRefiner | None) -> str:
        if ref is None or isinstance(ref, _UnavailableRefiner):
            return ""
        raw = str(getattr(ref, "provider_name", "") or "").strip().lower()
        return REFINER_PROVIDER_ALIASES.get(raw, raw) if raw else ""

    def _current_oauth_identity_locked(self) -> tuple[str, str]:
        if self.resolved_refiner_provider != "chatgpt" or self._oauth_snapshot is None:
            return "", ""
        prof, sub, status, has_scope, perms_ok, storage_err = self._oauth_snapshot
        if status == "connected" and has_scope and perms_ok and not storage_err and sub:
            return (prof or "default"), sub
        return "", ""

    def _compute_recent_receiver_identity_locked(self) -> tuple[str, str, str]:
        if self._is_local_cli_single_hop_asr():
            asr_prov = str(getattr(self.asr_provider, "provider_name", "") or "").strip().lower()
            return (asr_prov or "codex-cli"), "", ""
        if (
            isinstance(self.refiner, _UnavailableRefiner)
            or self._general_history_identity_mismatch
        ):
            return "", "", ""
        prov = self.resolved_refiner_provider
        if self._owns_refiner:
            actual_prov = self._actual_refiner_provider(self.refiner)
            if actual_prov and actual_prov != prov:
                return "", "", ""
        elif not prov or prov == "off":
            prov = str(getattr(self.refiner, "provider_name", "") or "").strip().lower()
        oauth_prof, oauth_sub = self._current_oauth_identity_locked()
        return prov, oauth_prof, oauth_sub

    def _compute_general_history_fingerprint_locked(self) -> str:
        if not self.cfg.refiner.general_history.enabled:
            return ""
        prov, oauth_prof, oauth_sub = self._compute_recent_receiver_identity_locked()
        if not prov:
            return ""
        return compute_receiver_fingerprint(
            provider=prov,
            base_url=self.cfg.refiner.effective_base_url(prov),
            model=self.cfg.refiner.effective_model(prov),
            oauth_profile=oauth_prof,
            oauth_account_sub=oauth_sub,
        )

    def _startup_general_history_after_lock(self) -> bool:
        with self._lock:
            self._recent_receiver_identity = self._compute_recent_receiver_identity_locked()
            fp = self._compute_general_history_fingerprint_locked()
            self._general_history_fingerprint = fp
            store = self.general_history
        return self._history_persistence.startup_after_lock(
            enabled=self.cfg.refiner.general_history.enabled,
            persist_mode=self.cfg.refiner.general_history.persist,
            store=store,
            receiver_fingerprint=fp,
            redact_fn=self._redact_str,
        )

    def _is_active_general_history(
        self,
        utt_history: GeneralHistoryStore | None,
        *,
        expected_gen: int | None = None,
    ) -> bool:
        with self._lock:
            if (
                utt_history is None
                or utt_history is not self.general_history
                or self._general_history_flushed
                or utt_history.frozen
            ):
                return False
            if expected_gen is not None and self._general_history_gen != expected_gen:
                return False
            return True

    def _is_active_recent_utterances(
        self,
        utt_recent: RecentUtteranceBuffer | None,
        *,
        expected_gen: int,
    ) -> bool:
        with self._lock:
            return (
                utt_recent is not None
                and utt_recent is self._recent_utterances
                and not self._stop_evt.is_set()
                and self._general_history_gen == expected_gen
            )

    def _on_general_history_committed(
        self, utt_history: GeneralHistoryStore | None, expected_gen: int
    ) -> None:
        if self.cfg.refiner.general_history.persist != "always":
            return
        with self._lock:
            if (
                utt_history is None
                or utt_history is not self.general_history
                or self._general_history_flushed
                or utt_history.frozen
                or self._general_history_gen != expected_gen
            ):
                return
            fp = self._general_history_fingerprint
        self._history_persistence.save_snapshot(
            utt_history,
            receiver_fingerprint=fp,
            redact_fn=self._redact_str,
            generation=expected_gen,
        )

    def _flush_general_history_on_close(self) -> None:
        with self._lock:
            if self._general_history_flushed:
                return
            self._general_history_flushed = True
            store = self.general_history
            if store is not None and (self._owns_general_history or self._history_persistence.owned):
                store.freeze()
            fp = self._general_history_fingerprint
            self._general_history_gen += 1
            self._recent_utterances.clear()
            close_gen = self._general_history_gen
        self._history_persistence.flush_on_close(
            store,
            persist_mode=self.cfg.refiner.general_history.persist,
            receiver_fingerprint=fp,
            redact_fn=self._redact_str,
            close_generation=close_gen,
        )

    def _build_unavailable_active_pipeline(
        self,
        *,
        asr_pipe: Mapping[str, Any],
        provider: str,
        reason: str,
        status_category: str = "unavailable",
        extra_refiner_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a schema-complete unavailable ``active_pipeline`` snapshot with formatted summary."""
        asr_dict = dict(asr_pipe)
        raw_ref_prov = str(self.cfg.refiner.provider or "auto").strip().lower()
        raw_ref_prov = REFINER_PROVIDER_ALIASES.get(raw_ref_prov, raw_ref_prov)
        ref_bypassed = bool(
            asr_dict.get("single_hop")
            and not self.cfg.refiner.force_on_single_hop
            and raw_ref_prov != "off"
        )
        ref_dict: dict[str, Any] = {
            "configured_provider": raw_ref_prov,
            "provider": provider,
            "model": "",
            "api": "",
            "base_url": "",
            "effort": "",
            "fast": bool(
                self.cfg.refiner.fast is True
                and not ref_bypassed
                and self.cfg.refiner.supports_fast(provider)
            ),
            "ready": False,
            "bypassed": ref_bypassed,
            "reason": reason,
            "alternatives": [],
            "status_category": status_category,
        }
        if extra_refiner_fields:
            ref_dict.update(extra_refiner_fields)
        return {
            "asr": asr_dict,
            "refiner": ref_dict,
            "summary": format_pipeline_summary(asr_dict, ref_dict),
        }

    def _pipeline_for_unavailable_refiner(
        self,
        ref: _UnavailableRefiner,
        *,
        asr_pipe: Mapping[str, Any],
        oauth_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build an unavailable ``active_pipeline`` snapshot directly from an ``_UnavailableRefiner``."""
        unavail_cat = ref.status_category
        if ref.provider_name == "codex-cli":
            extra_fields: Mapping[str, Any] = {"codex_cli_state": "error"}
        elif oauth_fields is not None:
            extra_fields = oauth_fields
        else:
            extra_fields = {
                "auth_status": (
                    "config_conflict" if unavail_cat == "config_conflict" else "unknown"
                ),
                "permissions_ok": True,
                "has_required_scope": False,
                "corrupted": unavail_cat == "corrupted",
            }
        return self._build_unavailable_active_pipeline(
            asr_pipe=asr_pipe,
            provider=ref.provider_name,
            reason=ref.reason,
            status_category=unavail_cat,
            extra_refiner_fields=extra_fields,
        )

    def _maybe_hot_reload_oauth_refiner(self, *, allow_codex_probe: bool = True) -> bool:
        """Single-stat lightweight hot-reload when ``auth/chatgpt.json`` changes.

        Normal token rotation on the same connected profile/account preserves the existing
        refiner instance and HTTP Keep-Alive pool; login/logout/profile-switch/reauth transitions
        safely swap ``self.refiner`` with deferred close for any in-flight utterances.
        """
        if not self._oauth_hot_reload_enabled or self._oauth_auth_dir is None or self._stop_evt.is_set():
            return False
        try:
            sig = oauth_stat_signature(self._oauth_auth_dir)
        except Exception:
            return False
        with self._lock:
            if self._stop_evt.is_set() or self._refiner_closed or sig == self._oauth_stat_sig:
                return False

        if allow_codex_probe:
            self._oauth_reload_lock.acquire()
        elif not self._oauth_reload_lock.acquire(blocking=False):
            return False
        try:
            try:
                sig = oauth_stat_signature(self._oauth_auth_dir)
            except Exception:
                return False
            with self._lock:
                if self._stop_evt.is_set() or self._refiner_closed or sig == self._oauth_stat_sig:
                    return False
                old_snap = self._oauth_snapshot
                cur_prov = self.resolved_refiner_provider
                had_identity_mismatch = self._general_history_identity_mismatch
                cur_ref_ready = bool(
                    isinstance(self.active_pipeline, Mapping)
                    and isinstance(self.active_pipeline.get("refiner"), Mapping)
                    and self.active_pipeline["refiner"].get("ready")
                )

            new_oauth_st: dict[str, Any] | None = None
            new_snap: tuple[str, str, str, bool, bool, bool] | None = None
            new_prov: str | None = None
            new_pipeline: dict[str, Any] | None = None
            new_refiner: BaseRefiner | None = None
            disabled_reason = ""
            oauth_drifted = False
            saw_drift = False
            reload_sig: tuple[int, ...] | object | None = sig
            try:
                for attempt in range(2):
                    if attempt > 0:
                        try:
                            reload_sig = oauth_stat_signature(self._oauth_auth_dir)
                        except Exception:
                            reload_sig = _OAUTH_SIG_NEEDS_CONVERGE
                    new_oauth_st, new_snap = self._inspect_oauth_state()
                    if (
                        self._is_codex_cli_single_hop_asr()
                        and self.cfg.asr.canonical_provider() == "auto"
                    ):
                        if _chatgpt_oauth_locks_auto(new_oauth_st):
                            with self._lock:
                                if not self._stop_evt.is_set() and not self._refiner_closed:
                                    asr_info_cur = dict(self.active_pipeline.get("asr") or {})
                                    asr_info_cur["ready"] = False
                                    asr_info_cur["reason"] = _CODEX_AUDIO_OAUTH_PAUSED_REASON
                                    ref_info_cur = self.active_pipeline.get("refiner")
                                    new_pipe_pause = {**self.active_pipeline, "asr": asr_info_cur}
                                    if isinstance(ref_info_cur, Mapping):
                                        new_pipe_pause["summary"] = format_pipeline_summary(
                                            asr_info_cur, ref_info_cur
                                        )
                                    self.active_pipeline = new_pipe_pause
                                    self._codex_audio_paused_by_oauth = True
                                    self._oauth_stat_sig = reload_sig
                                    self._oauth_snapshot = new_snap
                                    self._commit_cv.notify_all()
                            self._log_info(
                                "ChatGPT OAuth locked auto routing while codex-cli auto audio is active; "
                                "paused auto audio - run 'agent-voice-input restart' to re-select pipeline"
                            )
                            return False
                        with self._lock:
                            self._oauth_stat_sig = reload_sig
                            self._oauth_snapshot = new_snap
                        return False
                    if attempt == 0:
                        same_connected_account = (
                            not had_identity_mismatch
                            and cur_ref_ready
                            and old_snap is not None
                            and cur_prov == "chatgpt"
                            and old_snap[0] == new_snap[0]
                            and old_snap[1] == new_snap[1]
                            and old_snap[2:] == ("connected", True, True, False)
                            and new_snap[2:] == ("connected", True, True, False)
                        )
                        if same_connected_account:
                            with self._lock:
                                self._oauth_stat_sig = reload_sig
                                self._oauth_snapshot = new_snap
                            return False

                    if needs_codex_cli_auto_probe(
                        self.cfg, self._refiner_env, new_oauth_st
                    ):
                        auth_st = str(new_oauth_st.get("status") or "not_configured").strip().lower()
                        if cur_prov == "chatgpt" and auth_st != "connected":
                            status_cat = "logged_out" if auth_st == "logged_out" else "not_logged_in"
                            pending_reason = (
                                "ChatGPT OAuth changed; codex-cli auto-probe in progress"
                                if allow_codex_probe
                                else "ChatGPT OAuth changed; codex-cli auto-probe pending next utterance"
                            )
                            with self._lock:
                                if (
                                    not self._stop_evt.is_set()
                                    and not self._refiner_closed
                                    and self.resolved_refiner_provider == "chatgpt"
                                ):
                                    asr_pipe_copy = dict(self.active_pipeline.get("asr") or {})
                                    self.active_pipeline = self._build_unavailable_active_pipeline(
                                        asr_pipe=asr_pipe_copy,
                                        provider="chatgpt",
                                        reason=pending_reason,
                                        status_category=status_cat,
                                        extra_refiner_fields={
                                            "auth_status": auth_st,
                                            "permissions_ok": bool(
                                                new_oauth_st.get("permissions_ok", True)
                                            ),
                                            "has_required_scope": bool(
                                                new_oauth_st.get("has_required_scope", False)
                                            ),
                                            "corrupted": bool(
                                                new_oauth_st.get("corrupted", False)
                                            ),
                                        },
                                    )
                                    self._oauth_stat_sig = _OAUTH_SIG_NEEDS_CONVERGE
                        if not allow_codex_probe:
                            return False

                    new_pipe_snap = resolve_pipeline_snapshot(
                        self.cfg,
                        self.creds,
                        self._refiner_env,
                        oauth_status=new_oauth_st,
                    )
                    new_prov = new_pipe_snap.provider
                    actual_asr = str(getattr(self.asr_provider, "provider_name", "") or "").strip()
                    new_pipeline = new_pipe_snap.explain(
                        self.cfg,
                        self._refiner_env,
                        resolved_asr_provider=actual_asr or None,
                        resolved_provider=new_prov,
                    )
                    if actual_asr:
                        new_pipeline["asr"]["provider"] = actual_asr
                    new_pipeline["refiner"]["provider"] = new_prov
                    if not self._asr_key_ready:
                        new_pipeline["asr"]["ready"] = False
                    candidate_refiner: BaseRefiner = create_refiner(
                        self.cfg,
                        self.creds,
                        env=self._refiner_env,
                        runtime_dir=self.runtime_dir,
                        resolved_provider=new_prov,
                    )
                    try:
                        _, post_snap = self._inspect_oauth_state()
                        attempt_drifted = post_snap != new_snap
                    except Exception:
                        attempt_drifted = True
                    if not attempt_drifted:
                        new_refiner = candidate_refiner
                        oauth_drifted = False
                        break
                    self._safe_close_refiner_obj(candidate_refiner)
                    saw_drift = True
                    oauth_drifted = True
            except Exception as exc:
                safe_err = self._redact(exc)
                lock_chatgpt = (
                    saw_drift
                    or new_prov == "chatgpt"
                    or (
                        new_snap is not None
                        and new_snap[2] not in ("not_configured", "logged_out")
                    )
                    or (new_prov is None and cur_prov not in ("off", "chatgpt"))
                )
                if not lock_chatgpt:
                    if new_prov == "codex-cli":
                        disabled_reason = safe_err
                        status_cat = (
                            "config_conflict"
                            if isinstance(exc, ConfigError)
                            else "unavailable"
                        )
                        with self._lock:
                            asr_pipe_copy = dict(self.active_pipeline.get("asr") or {})
                        new_refiner = _UnavailableRefiner(
                            "codex-cli", safe_err, status_category=status_cat
                        )
                        new_pipeline = self._pipeline_for_unavailable_refiner(
                            new_refiner,
                            asr_pipe=asr_pipe_copy,
                        )
                    else:
                        self._log_info(f"oauth hot-reload skipped: {safe_err}")
                        return False
                if lock_chatgpt:
                    disabled_reason = safe_err
                    new_prov = "chatgpt"
                    if isinstance(exc, ConfigError):
                        status_cat = "config_conflict"
                        auth_st = "config_conflict"
                        perms_ok = True
                        has_scope = False
                    elif isinstance(exc, OAuthStorageError) or (
                        new_snap is not None and (new_snap[5] or new_snap[2] == "corrupted")
                    ):
                        status_cat = "corrupted"
                        auth_st = "corrupted"
                        perms_ok = False
                        has_scope = False
                    elif new_snap is not None and not new_snap[4]:
                        status_cat = "permissions_error"
                        auth_st = new_snap[2]
                        perms_ok = False
                        has_scope = bool(new_snap[3])
                    elif new_snap is not None and new_snap[2] == "connected" and not new_snap[3]:
                        status_cat = "missing_scope"
                        auth_st = "connected"
                        perms_ok = True
                        has_scope = False
                    elif new_snap is not None and new_snap[2] == "reauth_required":
                        status_cat = "reauth_required"
                        auth_st = "reauth_required"
                        perms_ok = True
                        has_scope = bool(new_snap[3])
                    else:
                        status_cat = "not_logged_in"
                        auth_st = new_snap[2] if new_snap is not None else "not_configured"
                        perms_ok = bool(new_snap[4]) if new_snap is not None else True
                        has_scope = bool(new_snap[3]) if new_snap is not None else False
                    with self._lock:
                        asr_pipe_copy = dict(self.active_pipeline.get("asr") or {})
                    new_refiner = _UnavailableRefiner("chatgpt", safe_err, status_category=status_cat)
                    new_pipeline = self._pipeline_for_unavailable_refiner(
                        new_refiner,
                        asr_pipe=asr_pipe_copy,
                        oauth_fields={
                            "auth_status": auth_st,
                            "permissions_ok": perms_ok,
                            "has_required_scope": has_scope,
                            "corrupted": status_cat == "corrupted",
                        },
                    )
                if saw_drift:
                    oauth_drifted = True
                elif new_snap is not None:
                    try:
                        _, post_snap = self._inspect_oauth_state()
                        oauth_drifted = post_snap != new_snap
                    except Exception:
                        oauth_drifted = True

            if oauth_drifted and new_refiner is None:
                drift_reason = (
                    "ChatGPT OAuth state changed during refiner reload; "
                    "falling back to ASR draft until state stabilizes"
                )
                disabled_reason = drift_reason
                new_prov = "chatgpt"
                new_snap = None
                with self._lock:
                    asr_pipe_copy = dict(self.active_pipeline.get("asr") or {})
                new_refiner = _UnavailableRefiner(
                    "chatgpt", drift_reason, status_category="unavailable"
                )
                new_pipeline = self._pipeline_for_unavailable_refiner(
                    new_refiner,
                    asr_pipe=asr_pipe_copy,
                )

            assert new_refiner is not None and new_pipeline is not None and new_prov is not None
            actual_prov = self._actual_refiner_provider(new_refiner)
            provider_mismatch = bool(actual_prov and actual_prov != new_prov)
            if provider_mismatch:
                new_prov = actual_prov
                new_pipeline["refiner"]["provider"] = actual_prov
            identity_mismatch = provider_mismatch or oauth_drifted

            close_now: BaseRefiner | None = None
            swapped = False
            clear_disk_history = False
            new_hist_gen = 0
            with self._lock:
                if self._stop_evt.is_set() or self._refiner_closed:
                    close_now = new_refiner
                else:
                    old_fp = self._general_history_fingerprint
                    old_recv_id = self._recent_receiver_identity
                    old_refiner = self.refiner
                    self.refiner = new_refiner
                    self.resolved_refiner_provider = new_prov
                    self.active_pipeline = new_pipeline
                    self._oauth_stat_sig = (
                        _OAUTH_SIG_NEEDS_CONVERGE if oauth_drifted else reload_sig
                    )
                    self._oauth_snapshot = None if oauth_drifted else new_snap
                    self._general_history_identity_mismatch = identity_mismatch
                    new_recv_id = self._compute_recent_receiver_identity_locked()
                    new_fp = self._compute_general_history_fingerprint_locked()
                    self._recent_receiver_identity = new_recv_id
                    self._general_history_fingerprint = new_fp
                    receiver_changed = bool(
                        identity_mismatch
                        or had_identity_mismatch
                        or new_recv_id != old_recv_id
                    )
                    history_changed = bool(
                        identity_mismatch
                        or had_identity_mismatch
                        or new_fp != old_fp
                    )
                    if receiver_changed or history_changed:
                        self._general_history_gen += 1
                        new_hist_gen = self._general_history_gen
                        self._recent_utterances = RecentUtteranceBuffer()
                    if history_changed:
                        if self.general_history is not None:
                            self.general_history.freeze()
                            self.general_history = GeneralHistoryStore(
                                self.cfg.refiner.general_history
                            )
                        clear_disk_history = True
                    swapped = True
                    if old_refiner is not new_refiner:
                        if self._refiner_instance_users.get(id(old_refiner), 0) > 0:
                            self._retiring_refiners[id(old_refiner)] = old_refiner
                        else:
                            close_now = old_refiner
            if swapped:
                self._attach_codex_cli_status_listener(new_refiner)
            if close_now is not None:
                self._safe_close_refiner_obj(close_now)
            if clear_disk_history:
                self._history_persistence.delete_snapshot(min_generation=new_hist_gen)
                self._log_info("general_history cleared on refiner receiver/account change")
            if swapped:
                if disabled_reason:
                    self._log_info(
                        f"oauth hot-reload disabled refiner (provider={new_prov}): {disabled_reason}"
                    )
                else:
                    snap_status = new_snap[2] if new_snap is not None else "unknown"
                    snap_profile = new_snap[0] if new_snap is not None else ""
                    self._log_info(
                        f"oauth hot-reload applied (provider={new_prov}, status={snap_status}, profile={snap_profile})"
                    )
            return swapped
        finally:
            self._oauth_reload_lock.release()

    def _maybe_oauth_keepalive(self, *, force: bool = False) -> bool:
        """Periodically trigger 14-day idle ChatGPT OAuth refresh every 6 hours without blocking hot paths."""
        if self._oauth_auth_dir is None or self._stop_evt.is_set():
            return False
        now = self.clock_fn()
        with self._oauth_keepalive_lock:
            if self._stop_evt.is_set():
                return False
            if not force and (now - self._last_oauth_keepalive_check) < _OAUTH_KEEPALIVE_CHECK_INTERVAL_SEC:
                return False
            if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
                return False
        with self._lock:
            if (
                self._stop_evt.is_set()
                or self.state != "idle"
                or self._recording_active
                or self._stopping_capture
            ):
                return False
        # Pick up ChatGPT login performed while daemon was idle on auto -> off/paid provider.
        self._maybe_hot_reload_oauth_refiner(allow_codex_probe=False)
        with self._lock:
            if (
                self._stop_evt.is_set()
                or self.resolved_refiner_provider != "chatgpt"
                or isinstance(self.refiner, NoopRefiner)
                or self._is_local_cli_single_hop_asr()
                or self.state != "idle"
                or self._recording_active
                or self._stopping_capture
            ):
                not_ready = True
            else:
                not_ready = False
        if not_ready:
            if not force:
                with self._oauth_keepalive_lock:
                    self._last_oauth_keepalive_check = now
            return False

        with self._oauth_keepalive_lock:
            if self._stop_evt.is_set():
                return False
            if not force and (now - self._last_oauth_keepalive_check) < _OAUTH_KEEPALIVE_CHECK_INTERVAL_SEC:
                return False
            if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
                return False
            self._last_oauth_keepalive_check = now
            auth_dir = self._oauth_auth_dir

            def _run_keepalive() -> None:
                cancel_fn = lambda: self._stop_evt.is_set() or self._root_cancel_token.is_cancelled()
                ka_deadline = time.monotonic() + _OAUTH_KEEPALIVE_TIMEOUT_SEC
                ka_http_fn = make_oauth_http_request_fn(
                    self._refiner_env,
                    cancel_token=self._root_cancel_token,
                    deadline=ka_deadline,
                )
                try:
                    refreshed = maybe_keepalive_refresh(
                        auth_dir,
                        timeout_sec=_OAUTH_KEEPALIVE_TIMEOUT_SEC,
                        cancel_check=cancel_fn,
                        http_request_fn=ka_http_fn,
                    )
                    if refreshed:
                        self._log_info("oauth idle keepalive refreshed ChatGPT credentials")
                except OAuthCancelledError:
                    pass
                except Exception as exc:
                    self._log_info(f"oauth idle keepalive skipped: {self._redact(exc)}")
                finally:
                    with self._oauth_keepalive_lock:
                        if self._keepalive_thread is threading.current_thread():
                            self._keepalive_thread = None

            th = threading.Thread(
                target=_run_keepalive,
                name="avi-oauth-keepalive",
                daemon=True,
            )
            self._keepalive_thread = th
            try:
                th.start()
                return True
            except Exception:
                if self._keepalive_thread is th:
                    self._keepalive_thread = None
                return False

    def _log_line(self, level_name: str, message: str) -> None:
        if getattr(self._log_local, "in_log", False):
            return
        self._log_local.in_log = True
        try:
            try:
                raw_lvl = str(level_name or "INFO").strip().upper()
                lvl = raw_lvl if raw_lvl in _VALID_DAEMON_LOG_LEVELS else "INFO"
                raw_flat = " ".join(str(message).splitlines())
                raw_flat = _DAEMON_LOG_CTRL_OTHER_RE.sub("", _DAEMON_LOG_CTRL_WS_RE.sub(" ", raw_flat))
                clean = self._redact(raw_flat[:4096])[:500]
                ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                line = f"{ts} [agent-voice-input] {lvl}: {clean}\n"
            except Exception:
                return
            with self._log_rotate_lock:
                try:
                    self._maybe_rotate_daemon_log_locked(force=True)
                except Exception:
                    pass
                stream = sys.stderr
                if stream is not None:
                    try:
                        stream.write(line)
                        stream.flush()
                    except Exception:
                        pass
        finally:
            self._log_local.in_log = False

    def _log_info(self, message: str) -> None:
        self._log_line("INFO", message)

    def acquire_lock(self) -> None:
        if self._lock_fd is not None:
            return
        self._lock_fd = acquire_daemon_lock(self.runtime_dir, self.lock_path, self.pid_path)
        self._owns_runtime_files = True

    @property
    def _main_hud_state(self) -> str:
        return self._last_main_hud.state

    @property
    def _main_hud_visible(self) -> bool:
        return self._last_main_hud.visible

    @property
    def _main_hud_bg_count(self) -> int:
        return self._last_main_hud.bg_count

    def _record_result_locked(
        self, summary: dict[str, Any], *, allow_older_seq: bool = True
    ) -> dict[str, Any]:
        summary.setdefault("id", generate_utterance_id())
        summary.setdefault("ts", format_local_iso_ts())
        summary.setdefault("version", __version__)
        summary.setdefault("build_id", self.build_id)
        prev_seq = int(self.last_result.get("seq_id") or 0) if self.last_result else 0
        new_seq = int(summary.get("seq_id") or 0)
        if allow_older_seq or not self.last_result or new_seq >= prev_seq:
            self.last_result = summary
        snap = dict(summary)
        self.recent_results.append(snap)
        return snap

    def _append_diag(self, summary: Mapping[str, Any]) -> None:
        rec = dict(summary)
        rec.setdefault("version", __version__)
        rec.setdefault("build_id", self.build_id)
        append_diag_record(self.runtime_dir, rec)
        self._maybe_rotate_daemon_log()
        self._maybe_prune_failed_audio()

    def is_current_seq(self, seq_id: int) -> bool:
        with self._lock:
            return not self._stop_evt.is_set() and self.seq_id == seq_id

    def _iter_pipeline_tasks_locked(self) -> Iterator[tuple[_QueuedUtterance, str]]:
        for t in self._pipeline_tasks:
            yield t, (t.stage or "recognizing")

    def _inflight_or_queued_count_locked(self) -> int:
        return sum(1 for t in self._pipeline_tasks if not t.cancel_token.is_cancelled())

    def _visible_inflight_count_locked(self) -> int:
        return sum(
            1
            for t in self._pipeline_tasks
            if not t.cancel_token.is_cancelled() and not t.silent_hud
        )

    def _raw_pending_count_locked(self) -> int:
        return len(self._pipeline_tasks)

    def _is_seq_inflight_locked(self, seq_id: int) -> bool:
        return any(
            t.seq_id == seq_id and not t.cancel_token.is_cancelled()
            for t in self._pipeline_tasks
        )

    def _derive_bg_stage_locked(self, *, visible_only: bool = False) -> str:
        for t in self._pipeline_tasks:
            if not t.cancel_token.is_cancelled() and (not visible_only or not t.silent_hud):
                return t.stage or "recognizing"
        return ""

    def _recompute_state_locked(self) -> str:
        if self._recording_active:
            st = "recording"
        elif bg := self._derive_bg_stage_locked():
            st = bg
        elif self._stopping_capture:
            st = "recognizing"
        else:
            st = "idle"
        self.state = st
        return st

    def _is_recording_or_stopping(self) -> bool:
        with self._lock:
            return self._recording_active or self._stopping_capture

    def _get_clipboard_busy_until(self) -> float:
        with self._lock:
            return self._clipboard_busy_until

    def _clear_recording_state_locked(self) -> None:
        self._capture_phase = "idle"
        self._startup_session = None
        self._startup_hud_shown = False
        self._startup_hud_text = ""
        self._recording_active = False
        self._recording_seq_id = -1
        self._recording_trigger_action = ""
        self._recording_shim_id = 0
        self._recording_origin_shim_id = 0
        self._cur_no_paste, self._cur_silent_hud, self._cur_loopback = False, False, False
        self._rec_recovery_count, self._rec_recovery_gap_ms = 0, 0
        self._rec_start_ms = None
        self._rec_startup_first_byte_ms = None
        self._rec_startup_deadzone_ms = None
        self._rec_startup_nonzero_timeout = False
        self._rec_startup_reopen_count = 0
        self._pending_recovery_toast_seq = -1
        self._pending_initial_silence_seq = -1
        self._pending_initial_silence_state = ""
        self._origin_probe = None
        self._origin_cancel_token = None

    def _cancel_startup_hud_timer(self) -> None:
        with self._lock:
            t, self._startup_hud_timer = self._startup_hud_timer, None
        if t is not None:
            t.cancel()

    def _effective_startup_hud_delay_sec(self, *, loopback: bool = False) -> float:
        base_delay = float(self._STARTUP_HUD_DELAY_SEC)
        if loopback or base_delay < 0.0:
            return base_delay
        raw_plat = getattr(self.platform, "startup_hud_delay_sec", None)
        if isinstance(raw_plat, (int, float)) and not isinstance(raw_plat, bool):
            plat_delay = float(raw_plat)
            if plat_delay >= 0.0:
                return plat_delay if base_delay == VoiceInputDaemon._STARTUP_HUD_DELAY_SEC else min(base_delay, plat_delay)
        return base_delay

    def _current_platform_shim_instance_id(self) -> int:
        fn = getattr(self.platform, "current_shim_instance_id", None)
        if not callable(fn):
            return 0
        try:
            raw = fn()
        except Exception:
            return 0
        return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0

    def _read_platform_startup_stats(self) -> tuple[int | None, int | None, bool, int]:
        fn = getattr(self.platform, "startup_stats", None)
        if not callable(fn):
            return None, None, False, 0
        try:
            raw = fn()
        except Exception:
            return None, None, False, 0
        if not isinstance(raw, Mapping):
            return None, None, False, 0
        raw_fb = raw.get("first_byte_ms")
        fb_ms = (
            max(0, int(raw_fb))
            if isinstance(raw_fb, (int, float)) and not isinstance(raw_fb, bool)
            else None
        )
        raw_dz = raw.get("deadzone_ms")
        dz_ms = (
            max(0, int(raw_dz))
            if isinstance(raw_dz, (int, float)) and not isinstance(raw_dz, bool)
            else None
        )
        nz_to = bool(raw.get("nonzero_timeout", False))
        raw_reopen = raw.get("reopen_count")
        reopen_cnt = (
            max(0, int(raw_reopen))
            if isinstance(raw_reopen, int) and not isinstance(raw_reopen, bool)
            else 0
        )
        return fb_ms, dz_ms, nz_to, reopen_cnt

    def _arm_startup_hud_timer(
        self, seq_id: int, startup_tok: CancelToken, *, loopback: bool = False
    ) -> None:
        delay_sec = self._effective_startup_hud_delay_sec(loopback=loopback)
        if delay_sec < 0.0:
            return
        t = threading.Timer(delay_sec, self._on_startup_hud_delay, args=(seq_id, startup_tok))
        t.daemon = True
        start_it = False
        with self._lock:
            old, self._startup_hud_timer = self._startup_hud_timer, None
            if (
                not self._stop_evt.is_set()
                and self._capture_phase == "starting"
                and self._startup_session is not None
                and self._startup_session.seq_id == seq_id
                and self._startup_session.startup_tok is startup_tok
                and not self._cur_silent_hud
            ):
                self._startup_hud_timer = t
                start_it = True
        if old is not None:
            old.cancel()
        if start_it:
            t.start()

    def _on_startup_hud_delay(self, seq_id: int, startup_tok: CancelToken) -> None:
        if self._stop_evt.is_set() or startup_tok.is_cancelled() or startup_tok.is_committed():
            return
        with self._hud_lock:
            calls: list[HudCall] = []
            with self._lock:
                sess = self._startup_session
                if (
                    not self._stop_evt.is_set()
                    and self._capture_phase == "starting"
                    and sess is not None
                    and sess.seq_id == seq_id
                    and sess.startup_tok is startup_tok
                    and not startup_tok.is_cancelled()
                    and not startup_tok.is_committed()
                    and not self._cur_silent_hud
                ):
                    lang = _resolve_effective_ui_language(
                        self.cfg, env=self.env, platform=self.platform
                    )
                    self._startup_hud_text = format_starting_mic_hud_text(lang)
                    self._startup_hud_shown = True
                    desired = self._derive_main_hud_locked()
                    calls, self._last_main_hud = plan_main_hud_transition(
                        self._last_main_hud,
                        desired,
                        rec_active=True,
                        clear_toast_on_main_enter=True,
                    )
            self._emit_hud_calls_unlocked(calls)

    def _wake_commit_waiters(self) -> None:
        with self._commit_cv:
            self._commit_cv.notify_all()

    def _prepare_utterance_hooks(self, task: _QueuedUtterance) -> None:
        """Bind root shutdown propagation & commit-gate wakeup hooks outside ``self._lock``."""
        if not task.wake_abort_id:
            task.wake_abort_id = task.cancel_token.register_abort(self._wake_commit_waiters)
        if not task.root_abort_id:
            task.root_abort_id = self._root_cancel_token.register_abort(
                lambda t=task: t.cancel_token.cancel(self._root_cancel_token.reason or "shutdown")
            )

    def _detach_task_hooks(self, task: _QueuedUtterance) -> None:
        rid, task.root_abort_id = task.root_abort_id, 0
        if rid:
            self._root_cancel_token.unregister_abort(rid)
        wid, task.wake_abort_id = task.wake_abort_id, 0
        if wid:
            task.cancel_token.unregister_abort(wid)

    def _enqueue_utterance_locked(self, task: _QueuedUtterance) -> None:
        self._pipeline_tasks.append(task)
        max_workers = max(1, int(self.PIPELINE_MAX_CONCURRENCY))
        if len(self._pipeline_workers) < max_workers:
            self._pipeline_workers.extend([None] * (max_workers - len(self._pipeline_workers)))
        elif len(self._pipeline_workers) > max_workers:
            self._pipeline_workers = self._pipeline_workers[:max_workers]
        unclaimed = sum(1 for t in self._pipeline_tasks if not t.claimed)
        target_workers = min(self._active_workers + unclaimed, max_workers)
        alive = sum(1 for w in self._pipeline_workers if w is not None and w.is_alive())
        if alive < target_workers:
            for idx, w in enumerate(self._pipeline_workers):
                if alive >= target_workers:
                    break
                if w is None or not w.is_alive():
                    self._pipeline_workers[idx] = spawn_cancellable(
                        self._pipeline_worker_loop,
                        args=(idx,),
                        name=f"avi-pipeline-worker-{idx}",
                        daemon=True,
                        start=True,
                    )
                    alive += 1
        self._commit_cv.notify_all()

    def _cancel_max_duration_timer(self) -> None:
        with self._lock:
            t, self._max_dur_timer = self._max_dur_timer, None
            wt, self._max_dur_warn_timer = self._max_dur_warn_timer, None
        if t is not None:
            t.cancel()
        if wt is not None:
            wt.cancel()

    def _arm_max_duration_timer(self, seq_id: int) -> None:
        max_sec = float(self.cfg.audio.max_duration_sec)
        if max_sec <= 0.0:
            return
        t = threading.Timer(max_sec, self._on_max_duration_timeout_async, args=(seq_id,))
        t.daemon = True
        wt: threading.Timer | None = None
        if not getattr(self.platform, "_hud_has_native_countdown_warn", False):
            warn_sec = center_countdown_warn_sec(max_sec)
            if warn_sec > 0:
                wt = threading.Timer(
                    max_sec - float(warn_sec),
                    self._on_max_duration_warn_timeout,
                    args=(seq_id, warn_sec),
                )
                wt.daemon = True
        start_it = False
        with self._lock:
            old, self._max_dur_timer = self._max_dur_timer, None
            old_w, self._max_dur_warn_timer = self._max_dur_warn_timer, None
            if not self._stop_evt.is_set() and self._recording_active and self._recording_seq_id == seq_id:
                self._max_dur_timer = t
                self._max_dur_warn_timer = wt
                start_it = True
        if old is not None:
            old.cancel()
        if old_w is not None:
            old_w.cancel()
        if start_it:
            t.start()
            if wt is not None:
                wt.start()

    def _on_max_duration_warn_timeout(self, seq_id: int, remain_sec: int) -> None:
        if self._stop_evt.is_set():
            return
        with self._hud_lock:
            with self._lock:
                if (
                    self._stop_evt.is_set()
                    or not self._recording_active
                    or self._recording_seq_id != seq_id
                    or self._cur_silent_hud
                    or self._capture_phase != "live"
                ):
                    return
                self._max_dur_warn_timer = None
            now = self.clock_fn()
            if (
                self._active_terminal_failure_until > 0.0
                and now >= self._active_terminal_failure_until
            ):
                self._active_terminal_failure_until = 0.0
            if (
                self._initial_silence_toast_seq is not None
                or self._active_terminal_failure_until > now
            ):
                return
            lang = _resolve_effective_ui_language(
                self.cfg, env=self.env, platform=self.platform
            )
            msg = format_max_duration_warn_hud_text(remain_sec, lang=lang)
            warn_dur_ms = max(1000, int(remain_sec) * 1000)
            self._emit_hud_calls_unlocked(
                [("max_duration_warn", msg, warn_dur_ms, "toast", False, None, 0)]
            )
            if not self._stop_evt.is_set() and getattr(self.platform, "hud", None) is not None:
                self._max_dur_warn_toast_seq = seq_id

    def _on_max_duration_timeout_async(self, seq_id: int | None) -> None:
        if seq_id is None or self._stop_evt.is_set():
            return
        old_t: threading.Timer | None = None
        old_w: threading.Timer | None = None
        with self._lock:
            if self._stop_evt.is_set() or not self._recording_active or self._recording_seq_id != seq_id:
                return
            old_t, self._max_dur_timer = self._max_dur_timer, None
            old_w, self._max_dur_warn_timer = self._max_dur_warn_timer, None
        if old_t is not None:
            old_t.cancel()
        if old_w is not None:
            old_w.cancel()
        self._enqueue_trigger_cmd(
            "toggle",
            expected_seq_id=seq_id,
            stop_reason="max_duration",
            wait=False,
        )

    def _on_max_duration_timeout(self, seq_id: int) -> None:
        if self._stop_evt.is_set():
            return
        with self._lock:
            if self._stop_evt.is_set() or not self._recording_active or self._recording_seq_id != seq_id:
                return
        self._enqueue_trigger_cmd(
            "toggle",
            expected_seq_id=seq_id,
            stop_reason="max_duration",
            wait=True,
        )

    def _redact_str(self, text: str) -> str:
        return redact_secrets(text, self.env, cfg=self.cfg, extra_secrets=self.creds.all_secret_values())

    def _redact(self, exc: Exception) -> str:
        return self._redact_str(str(exc))

    def _single_hop_hud_text_locked(self) -> str:
        if (
            _is_single_hop_asr_provider(self.asr_provider)
            and not self.cfg.refiner.force_on_single_hop
        ):
            lang = _resolve_effective_ui_language(
                self.cfg, env=self.env, platform=self.platform
            )
            return format_single_hop_hud_text(lang)
        return ""

    def _derive_main_hud_locked(self) -> MainHudState:
        capture_silent = (
            self._stopping_silent_hud
            if self._capture_phase == "stopping"
            else self._cur_silent_hud
        )
        return derive_main_hud(
            capture_phase=self._capture_phase,
            capture_silent=capture_silent,
            startup_hud_shown=self._startup_hud_shown,
            startup_text=self._startup_hud_text,
            visible_bg_stage=self._derive_bg_stage_locked(visible_only=True),
            visible_bg_count=self._visible_inflight_count_locked(),
            single_hop_hud_text=self._single_hop_hud_text_locked(),
        )

    def _sync_hud(
        self,
        *,
        clear_toast_on_main_enter: bool = False,
        event_state: str = "",
        event_text: str = "",
        event_duration_ms: int = 0,
        event_silent: bool = False,
        only_if_seq: int | None = None,
        max_event_seq: int | None = None,
        skip_if_capture_busy: bool = False,
    ) -> str:
        """Derive expected main-layer HUD from locked state snapshot and emit minimal diff + optional event."""
        with self._hud_lock:
            calls: list[HudCall] = []
            with self._lock:
                if not self._stop_evt.is_set():
                    rec_active = self._recording_active or self._stopping_capture
                    if not (skip_if_capture_busy and rec_active):
                        desired = self._derive_main_hud_locked()
                        eff_event = event_state
                        if (
                            only_if_seq is not None
                            and not desired.visible
                            and self._rec_seq_id != only_if_seq
                        ):
                            eff_event = ""
                        if (
                            eff_event
                            and max_event_seq is not None
                            and self._last_visible_result_seq > max_event_seq
                        ):
                            eff_event = ""
                        calls, self._last_main_hud = plan_main_hud_transition(
                            self._last_main_hud,
                            desired,
                            rec_active=rec_active,
                            clear_toast_on_main_enter=clear_toast_on_main_enter,
                            event_state=eff_event,
                            event_text=event_text,
                            event_duration_ms=event_duration_ms,
                            event_silent=event_silent,
                        )
                cur_state = self._recompute_state_locked()
            self._emit_hud_calls_unlocked(calls)
        return cur_state

    def _apply_direct_hud_to_last_main_locked(
        self,
        state: str,
        *,
        text: str = "",
        layer: str | None = None,
        clear_main: bool | None = None,
        bg_count: int = 0,
    ) -> None:
        st = state.strip().lower()
        lyr = (layer or "").strip().lower()
        if lyr == "toast":
            if clear_main is True:
                self._last_main_hud = MainHudState()
            return
        if st in ("recording", "recognizing", "processing", "refining"):
            self._last_main_hud = MainHudState(
                state=st,
                text=text,
                bg_count=(max(0, int(bg_count)) if st == "recording" else 0),
                layer=layer,
            )
        elif st in ("hide", "hide_all", "idle", "done", "copied") or clear_main is True:
            self._last_main_hud = MainHudState()

    def _invoke_platform_hud_unlocked(
        self,
        state: str,
        *,
        text: str = "",
        duration_ms: int = 0,
        layer: str | None = None,
        clear_main: bool | None = None,
        clear_toast: bool | None = None,
        bg_count: int = 0,
    ) -> None:
        if (fn := getattr(self.platform, "hud", None)) is None:
            return
        kw: dict[str, Any] = {}
        if text:
            kw["text"] = text
        if duration_ms > 0:
            kw["duration_ms"] = duration_ms
        if layer is not None:
            kw["layer"] = layer
        if clear_main is not None:
            kw["clear_main"] = clear_main
        if clear_toast is not None:
            kw["clear_toast"] = clear_toast
        if bg_count > 0:
            kw["bg_count"] = int(bg_count)
        try:
            fn(state, **kw)
        except TypeError:
            raise
        except Exception:
            pass

    def _platform_has_standalone_failure_slot(self) -> bool:
        return bool(getattr(self.platform, "_hud_has_standalone_failure_slot", False))

    def _platform_has_pending_or_active_alerts(self) -> bool:
        fn = getattr(self.platform, "has_pending_or_active_alerts", None)
        if not callable(fn):
            return False
        try:
            return bool(fn())
        except Exception:
            return False

    def _is_center_toast_protected_unlocked(self, now: float) -> bool:
        if self._active_center_toast_until > 0.0 and now >= self._active_center_toast_until:
            self._active_center_toast_until = 0.0
        if self._active_terminal_failure_until > 0.0 and now >= self._active_terminal_failure_until:
            self._active_terminal_failure_until = 0.0
        if self._active_standalone_alert_until > 0.0 and now >= self._active_standalone_alert_until:
            self._active_standalone_alert_until = 0.0
        return (
            self._initial_silence_toast_seq is not None
            or self._max_dur_warn_toast_seq is not None
            or self._active_center_toast_until > now
        )

    def _emit_hud_calls_unlocked(
        self,
        calls: Sequence[tuple[str, str, int, str | None, bool | None, bool | None, int]],
        *,
        non_preempting: bool = False,
    ) -> None:
        if not calls or getattr(self.platform, "hud", None) is None or self._stop_evt.is_set():
            return
        for st_n, txt_n, dur_n, lyr_n, clr_m_n, clr_t_n, bg_n in calls:
            if self._stop_evt.is_set():
                break
            st_low = (st_n or "").strip().lower()
            base_layer = hud_layer_for_state(st_low)
            lyr_low = (lyr_n or "").strip().lower()
            eff_layer = (
                "control"
                if base_layer == "control"
                else (lyr_low if lyr_low in ("main", "toast") else base_layer)
            )
            now = self.clock_fn()
            center_protected = self._is_center_toast_protected_unlocked(now)

            if eff_layer == "control":
                if st_low in ("hide_toast", "hide_all") or clr_t_n is True:
                    self._initial_silence_toast_seq = None
                    self._max_dur_warn_toast_seq = None
                    self._active_center_toast_until = 0.0
                    self._active_terminal_failure_until = 0.0
                    if st_low == "hide_all" or clr_t_n is True:
                        self._active_standalone_alert_until = 0.0
                elif center_protected and clr_t_n is None:
                    clr_t_n = False
                self._invoke_platform_hud_unlocked(
                    st_n,
                    text=txt_n,
                    duration_ms=dur_n,
                    layer=lyr_n,
                    clear_main=clr_m_n,
                    clear_toast=clr_t_n,
                    bg_count=bg_n,
                )
                continue

            if eff_layer == "main":
                if st_low == "recording" and clr_t_n is not False:
                    self._initial_silence_toast_seq = None
                    self._max_dur_warn_toast_seq = None
                    self._active_center_toast_until = 0.0
                    self._active_terminal_failure_until = 0.0
                    self._active_standalone_alert_until = 0.0
                elif center_protected:
                    clr_t_n = False
                self._invoke_platform_hud_unlocked(
                    st_n,
                    text=txt_n,
                    duration_ms=dur_n,
                    layer=lyr_n,
                    clear_main=clr_m_n,
                    clear_toast=clr_t_n,
                    bg_count=bg_n,
                )
                continue

            # eff_layer == "toast"
            if (
                not non_preempting
                and self._platform_has_standalone_failure_slot()
                and st_low in RETRYABLE_FAILURE_HUD_STATES
            ):
                eff_dur_ms = dur_n if dur_n > 0 else default_hud_duration_ms(st_low)
                if eff_dur_ms > 0:
                    self._active_standalone_alert_until = max(
                        self._active_standalone_alert_until, now + eff_dur_ms / 1000.0
                    )
                self._invoke_platform_hud_unlocked(
                    st_n,
                    text=txt_n,
                    duration_ms=dur_n,
                    layer=lyr_n,
                    clear_main=clr_m_n,
                    clear_toast=False if center_protected else clr_t_n,
                    bg_count=bg_n,
                )
                continue

            if not non_preempting and is_center_hud_state(st_low):
                if (
                    st_low != "initial_silence"
                    and st_low not in TERMINAL_FAILURE_HUD_STATES
                    and self._initial_silence_toast_seq is not None
                ):
                    if clr_m_n is True:
                        self._invoke_platform_hud_unlocked("hide", clear_toast=False)
                    continue
                if st_low in ("initial_silence", "max_duration_warn", "max_duration"):
                    if self._active_terminal_failure_until > now:
                        if clr_m_n is True:
                            self._invoke_platform_hud_unlocked("hide", clear_toast=False)
                        continue
                if st_low == "initial_silence":
                    self._max_dur_warn_toast_seq = None
                    self._active_center_toast_until = 0.0
                elif st_low == "max_duration_warn":
                    self._active_center_toast_until = 0.0
                else:
                    eff_dur_ms = dur_n if dur_n > 0 else default_hud_duration_ms(st_low)
                    until = now + eff_dur_ms / 1000.0 if eff_dur_ms > 0 else 0.0
                    self._initial_silence_toast_seq = None
                    self._max_dur_warn_toast_seq = None
                    self._active_center_toast_until = until
                    self._active_terminal_failure_until = (
                        until if st_low in TERMINAL_FAILURE_HUD_STATES else 0.0
                    )
                self._invoke_platform_hud_unlocked(
                    st_n,
                    text=txt_n,
                    duration_ms=dur_n,
                    layer=lyr_n,
                    clear_main=clr_m_n,
                    clear_toast=clr_t_n,
                    bg_count=bg_n,
                )
                continue

            if center_protected:
                if clr_m_n is True:
                    self._invoke_platform_hud_unlocked("hide", clear_toast=False)
                continue

            self._invoke_platform_hud_unlocked(
                st_n,
                text=txt_n,
                duration_ms=dur_n,
                layer=lyr_n,
                clear_main=clr_m_n,
                clear_toast=clr_t_n,
                bg_count=bg_n,
            )

    def _compute_asr_key_ready(self) -> bool:
        asr_info = self.active_pipeline.get("asr")
        if not isinstance(asr_info, Mapping):
            return False
        eff_prov = str(asr_info.get("provider") or "").strip().lower()
        if not eff_prov:
            return False
        if eff_prov in ("codex-cli", "agy"):
            # Local CLI audio providers (codex-cli / agy) use local CLI logins rather than an .env API key;
            # never lock out hotkeys via missing_asr_key so runtime auth/CLI errors surface accurately.
            return True
        if not bool(asr_info.get("ready")):
            return False
        if (
            not self.cfg.asr.api_key_env.strip()
            and eff_prov == "openai-compatible"
            and is_loopback_url(self.cfg.asr.effective_base_url(eff_prov))
            and (
                self.creds.openai is None
                or find_invalid_credential_reason(self.creds.openai.value) is None
            )
        ):
            return True
        if self.cfg.asr.api_key_env.strip():
            item = self.creds.asr_custom
        elif eff_prov == "openai-compatible":
            item = self.creds.openai
        elif eff_prov == "doubao":
            item = self.creds.doubao_key
        else:
            item = self.creds.for_provider(eff_prov)
        if item is not None and (
            is_template_placeholder_value(item.value)
            or find_invalid_credential_reason(item.value) is not None
        ):
            return False
        if (
            eff_prov == "doubao"
            and not (
                item is not None
                and item.source_env.strip().upper() == "DOUBAO_SPEECH_API_KEY"
            )
            and self.creds.doubao_app_id is not None
            and (
                is_template_placeholder_value(self.creds.doubao_app_id.value)
                or find_invalid_credential_reason(self.creds.doubao_app_id.value) is not None
            )
        ):
            return False
        return True

    def _has_config_drifted(self) -> bool:
        if not self.config_sig:
            return False
        try:
            cur_sig = compute_config_signature(self.cfg.config_path or None, self.env)
        except Exception:
            return False
        return bool(cur_sig) and cur_sig != self.config_sig

    def _hud(
        self,
        state: str,
        *,
        text: str = "",
        duration_ms: int = 0,
        layer: str | None = None,
        clear_main: bool | None = None,
        clear_toast: bool | None = None,
        bg_count: int = 0,
    ) -> None:
        with self._hud_lock:
            with self._lock:
                self._apply_direct_hud_to_last_main_locked(
                    state, text=text, layer=layer, clear_main=clear_main, bg_count=bg_count
                )
            self._emit_hud_calls_unlocked(
                [(state, text, duration_ms, layer, clear_main, clear_toast, bg_count)]
            )

    def _on_recorder_recovered(self, gap_ms: int = 0, *, seq_id: int | None = None) -> None:
        norm_gap = max(0, int(gap_ms or 0))
        with self._hud_lock:
            emit_toast = False
            with self._lock:
                if self._stop_evt.is_set() or not self._recording_active:
                    return
                if seq_id is not None and self._recording_seq_id != seq_id:
                    return
                rec_seq = self._recording_seq_id
                self._rec_recovery_count += 1
                self._rec_recovery_gap_ms += norm_gap
                if self._pending_initial_silence_seq == rec_seq:
                    self._pending_initial_silence_seq = -1
                    self._pending_initial_silence_state = ""
                if not self._cur_silent_hud and norm_gap >= 250:
                    if self._capture_phase == "live" and self._last_main_hud.state == "recording":
                        emit_toast = True
                    else:
                        self._pending_recovery_toast_seq = rec_seq
            if emit_toast:
                if self._initial_silence_toast_seq == rec_seq:
                    self._initial_silence_toast_seq = None
                self._emit_hud_calls_unlocked([("audio_recovered", "", 0, None, False, None, 0)])
            elif self._initial_silence_toast_seq == rec_seq:
                self._initial_silence_toast_seq = None
                self._emit_hud_calls_unlocked([("hide_toast", "", 0, None, None, None, 0)])

    def _dismiss_initial_silence_toast(
        self,
        seq_id: int | None,
        *,
        allow_during_shutdown: bool = False,
        clear_timed: bool = False,
        keep_max_dur_warn: bool = False,
    ) -> None:
        with self._hud_lock:
            now = self.clock_fn()
            if self._active_center_toast_until > 0.0 and now >= self._active_center_toast_until:
                self._active_center_toast_until = 0.0
            if self._active_terminal_failure_until > 0.0 and now >= self._active_terminal_failure_until:
                self._active_terminal_failure_until = 0.0
            if self._active_standalone_alert_until > 0.0 and now >= self._active_standalone_alert_until:
                self._active_standalone_alert_until = 0.0
            clear_alerts = bool(clear_timed and not allow_during_shutdown)
            had_timed = bool(
                clear_timed
                and (
                    self._active_center_toast_until > now
                    or self._active_terminal_failure_until > now
                    or (
                        clear_alerts
                        and (
                            self._active_standalone_alert_until > now
                            or self._platform_has_pending_or_active_alerts()
                        )
                    )
                )
            )
            if clear_timed:
                self._active_center_toast_until = 0.0
                self._active_terminal_failure_until = 0.0
                if clear_alerts:
                    self._active_standalone_alert_until = 0.0
            matched_silence = (
                self._initial_silence_toast_seq is not None
                and (seq_id is None or self._initial_silence_toast_seq == seq_id)
            )
            if matched_silence:
                self._initial_silence_toast_seq = None
            matched_warn = (
                not keep_max_dur_warn
                and self._max_dur_warn_toast_seq is not None
                and (seq_id is None or self._max_dur_warn_toast_seq == seq_id)
            )
            if matched_warn:
                self._max_dur_warn_toast_seq = None
            if not matched_silence and not matched_warn and not had_timed:
                return
            if allow_during_shutdown:
                self._invoke_platform_hud_unlocked("hide_toast")
            else:
                self._emit_hud_calls_unlocked(
                    [("hide_toast", "", 0, None, None, True if clear_alerts else None, 0)]
                )

    def _dismiss_center_toast_on_idle_cancel(self) -> bool:
        """Dismiss an active timed center alert / Linux standalone alert on unscoped idle cancel."""
        with self._hud_lock:
            with self._lock:
                if self._stop_evt.is_set() or self._recording_active:
                    return False
            now = self.clock_fn()
            if self._active_center_toast_until > 0.0 and now >= self._active_center_toast_until:
                self._active_center_toast_until = 0.0
            if self._active_terminal_failure_until > 0.0 and now >= self._active_terminal_failure_until:
                self._active_terminal_failure_until = 0.0
            if self._active_standalone_alert_until > 0.0 and now >= self._active_standalone_alert_until:
                self._active_standalone_alert_until = 0.0
            if (
                self._initial_silence_toast_seq is not None
                or self._max_dur_warn_toast_seq is not None
            ):
                return False
            had_active = (
                self._active_center_toast_until > now
                or self._active_terminal_failure_until > now
                or self._active_standalone_alert_until > now
                or self._platform_has_pending_or_active_alerts()
            )
            if not had_active:
                return False
            self._active_center_toast_until = 0.0
            self._active_terminal_failure_until = 0.0
            self._active_standalone_alert_until = 0.0
            self._emit_hud_calls_unlocked([("hide_toast", "", 0, None, None, True, 0)])
            return True

    def _dismiss_active_alerts_on_unscoped_pipeline_cancel_unlocked(self) -> None:
        """Clear any active/pending centered or standalone alerts on unscoped (seq_id=None) pipeline cancel.

        Caller MUST hold ``self._hud_lock`` (and NOT ``self._lock``).
        """
        now = self.clock_fn()
        if self._active_center_toast_until > 0.0 and now >= self._active_center_toast_until:
            self._active_center_toast_until = 0.0
        if self._active_terminal_failure_until > 0.0 and now >= self._active_terminal_failure_until:
            self._active_terminal_failure_until = 0.0
        if self._active_standalone_alert_until > 0.0 and now >= self._active_standalone_alert_until:
            self._active_standalone_alert_until = 0.0
        had_active = (
            self._initial_silence_toast_seq is not None
            or self._max_dur_warn_toast_seq is not None
            or self._active_center_toast_until > now
            or self._active_terminal_failure_until > now
            or self._active_standalone_alert_until > now
            or self._platform_has_pending_or_active_alerts()
        )
        self._initial_silence_toast_seq = None
        self._max_dur_warn_toast_seq = None
        self._active_center_toast_until = 0.0
        self._active_terminal_failure_until = 0.0
        self._active_standalone_alert_until = 0.0
        if had_active:
            self._emit_hud_calls_unlocked([("hide_toast", "", 0, None, None, True, 0)])

    def _emit_initial_silence_toast_unlocked(self, seq_id: int, state: str) -> None:
        now = self.clock_fn()
        if self._active_terminal_failure_until > 0.0 and now >= self._active_terminal_failure_until:
            self._active_terminal_failure_until = 0.0
        if self._active_terminal_failure_until > now:
            return
        lang = _resolve_effective_ui_language(
            self.cfg, env=self.env, platform=self.platform
        )
        msg = format_initial_silence_hud_text(state, lang=lang)
        self._emit_hud_calls_unlocked(
            [("initial_silence", msg, 0, "toast", False, None, 0)]
        )
        if not self._stop_evt.is_set() and getattr(self.platform, "hud", None) is not None:
            self._initial_silence_toast_seq = seq_id

    def _on_initial_silence_state(self, seq_id: int | None, state: str) -> None:
        st = (state or "").strip().lower()
        if seq_id is None or st not in ("all_zero", "low_level", "active"):
            return
        with self._hud_lock:
            with self._lock:
                if (
                    self._stop_evt.is_set()
                    or not self._recording_active
                    or self._recording_seq_id != seq_id
                    or self._cur_loopback
                    or self._cur_silent_hud
                ):
                    return
                if st == "active":
                    if self._pending_initial_silence_seq == seq_id:
                        self._pending_initial_silence_seq = -1
                        self._pending_initial_silence_state = ""
                elif self._capture_phase != "live" or self._last_main_hud.state != "recording":
                    self._pending_initial_silence_seq = seq_id
                    self._pending_initial_silence_state = st
                    return
            if st == "active":
                if self._initial_silence_toast_seq == seq_id:
                    self._initial_silence_toast_seq = None
                    self._emit_hud_calls_unlocked(
                        [("hide_toast", "", 0, None, None, None, 0)]
                    )
                return
            self._emit_initial_silence_toast_unlocked(seq_id, st)

    def _on_recorder_lost_async(self, *, seq_id: int | None = None) -> None:
        self._enqueue_capture_cmd(
            "recorder_lost",
            {"seq_id": seq_id, "arrival_ts": self.clock_fn()},
            wait=False,
        )

    def _on_recorder_lost(self, *, seq_id: int | None = None) -> None:
        wait = threading.current_thread() is not self._capture_thread
        self._enqueue_capture_cmd(
            "recorder_lost",
            {"seq_id": seq_id, "arrival_ts": self.clock_fn()},
            wait=wait,
        )

    def _exec_recorder_lost_on_lane(
        self, *, seq_id: int | None = None, arrival_ts: float | None = None
    ) -> dict[str, Any]:
        entry_ts = self.clock_fn()
        lost_start_ts = entry_ts if arrival_ts is None else min(arrival_ts, entry_ts)
        with self._lock:
            if self._stop_evt.is_set() or not self._recording_active:
                return {"ok": True, "ignored": "not_recording"}
            if seq_id is not None and self._recording_seq_id != seq_id:
                return {"ok": True, "ignored": "stale_seq"}
            cur_seq = self._recording_seq_id
            eff_no_paste = self._cur_no_paste
            eff_silent = self._cur_silent_hud
            rec_cnt, rec_gap = self._rec_recovery_count, self._rec_recovery_gap_ms
            rec_start_ms = self._rec_start_ms
            startup_fb_ms = self._rec_startup_first_byte_ms
            startup_dz_ms = self._rec_startup_deadzone_ms
            startup_nz_to = self._rec_startup_nonzero_timeout
            startup_reopen_cnt = self._rec_startup_reopen_count
            origin_probe_snap = self._origin_probe
            origin_tok_snap = self._origin_cancel_token
            origin_shim_id_snap = self._recording_origin_shim_id
            win_snap = self._origin_win
            self._clear_recording_state_locked()
            self._capture_phase = "stopping"
            self._stopping_capture = True
            self._stopping_silent_hud = eff_silent
            self._recompute_state_locked()
        self._cancel_max_duration_timer()
        self._cancel_startup_hud_timer()
        self._dismiss_initial_silence_toast(cur_seq)
        # Exit the recording main HUD slot before potentially blocking stop_recording(drain=False)
        # so native host-clock countdown toasts (macOS/Windows) dismiss immediately.
        if not self._stop_evt.is_set() and not eff_silent:
            self._sync_hud()
        stop_perm_exc: MicrophoneUnavailableError | None = None
        try:
            raw_wav, src_used = self.platform.stop_recording(drain=False)
        except MicrophoneUnavailableError as exc:
            raw_wav = bytes(getattr(exc, "_raw_wav", b"") or b"")
            src_used = str(getattr(exc, "_audio_source", "") or "")
            if str(getattr(exc, "reason_code", "")) == "mic_permission":
                stop_perm_exc = exc
        except Exception:
            raw_wav, src_used = b"", ""
        snap_audio_err = str(getattr(self.platform, "last_audio_error", "") or "")
        if startup_dz_ms is None or startup_reopen_cnt <= 0:
            post_fb, post_dz, _, post_reopen = self._read_platform_startup_stats()
            if startup_fb_ms is None and post_fb is not None:
                startup_fb_ms = post_fb
            if startup_dz_ms is None and post_dz is not None:
                startup_dz_ms = post_dz
            if startup_reopen_cnt <= 0 and post_reopen > 0:
                startup_reopen_cnt = post_reopen
        gate = None
        if len(raw_wav) > 44:
            try:
                gate = process_wav(raw_wav, self.cfg.audio, silence_trim="off")
            except Exception:
                gate = None
        lost_ts = self.clock_fn()
        if gate is None or not gate.passed:
            if origin_tok_snap is not None:
                origin_tok_snap.cancel("cancelled")
            is_perm = stop_perm_exc is not None
            toast_st = (
                str(getattr(stop_perm_exc, "hud_state", "mic_permission") or "mic_permission")
                if is_perm
                else "mic_disconnected"
            )
            toast_dur = 0
            lr_lost: dict[str, Any] = {
                "seq_id": cur_seq,
                "ok": False,
                "skipped_reason": "mic_permission" if is_perm else "mic_disconnected",
                "audio_source": src_used,
                "error": self._redact(stop_perm_exc)
                if stop_perm_exc is not None
                else self._redact_str(snap_audio_err or "mic_disconnected"),
            }
            if not is_perm:
                lr_lost["capture_interrupted"] = True
                if rec_cnt > 0:
                    lr_lost["recovery_count"] = rec_cnt
                    lr_lost["recovery_gap_ms"] = rec_gap
            if rec_start_ms is not None:
                lr_lost["rec_start_ms"] = max(0, int(rec_start_ms))
            if startup_fb_ms is not None:
                lr_lost["startup_first_byte_ms"] = max(0, int(startup_fb_ms))
            if startup_dz_ms is not None:
                lr_lost["startup_deadzone_ms"] = max(0, int(startup_dz_ms))
            if startup_nz_to:
                lr_lost["startup_nonzero_timeout"] = True
            if startup_reopen_cnt > 0:
                lr_lost["startup_reopen_count"] = int(startup_reopen_cnt)
            with self._lock:
                self._capture_phase = "idle"
                self._stopping_capture = False
                self._stopping_silent_hud = False
                if not self._recording_active and self._rec_seq_id == cur_seq:
                    self._recorder_lost_seq = cur_seq
                    self._recorder_lost_start_ts = lost_start_ts
                    self._recorder_lost_ts = lost_ts
                    self._recorder_lost_stop_absorbed = False
                lost_snap = self._record_result_locked(lr_lost)
                self._recompute_state_locked()
            self._append_diag(lost_snap)
            if not eff_silent:
                self._sync_hud(
                    event_state=toast_st,
                    event_duration_ms=toast_dur,
                    only_if_seq=cur_seq,
                    skip_if_capture_busy=True,
                )
                self.platform.beep("error")
            return {"ok": False, "skipped_reason": lr_lost["skipped_reason"], "seq_id": cur_seq}
        task = _QueuedUtterance(
            seq_id=cur_seq,
            raw_wav=raw_wav,
            audio_source=src_used,
            origin_win=win_snap,
            no_paste=eff_no_paste,
            silent_hud=eff_silent,
            recorder_lost=True,
            recovery_count=rec_cnt,
            recovery_gap_ms=rec_gap,
            audio_error=snap_audio_err,
            enqueued_ts=self.clock_fn(),
            origin_probe=origin_probe_snap,
            origin_cancel_token=origin_tok_snap,
            origin_shim_instance_id=origin_shim_id_snap,
            rec_start_ms=rec_start_ms,
            startup_first_byte_ms=startup_fb_ms,
            startup_deadzone_ms=startup_dz_ms,
            startup_nonzero_timeout=startup_nz_to,
            startup_reopen_count=startup_reopen_cnt,
        )
        self._prepare_utterance_hooks(task)
        with self._commit_cv:
            self._capture_phase = "idle"
            self._stopping_capture = False
            self._stopping_silent_hud = False
            if self._stop_evt.is_set():
                self._recompute_state_locked()
                stopping_abort = True
            else:
                stopping_abort = False
                if self._rec_seq_id == cur_seq:
                    self._recorder_lost_seq = cur_seq
                    self._recorder_lost_start_ts = lost_start_ts
                    self._recorder_lost_ts = lost_ts
                    self._recorder_lost_stop_absorbed = False
                self._enqueue_utterance_locked(task)
                self._recompute_state_locked()
        if stopping_abort:
            # Fire origin-probe abort callbacks strictly outside _commit_cv so _commit_cv
            # never wraps subprocess pg_lock / os.killpg work.
            if origin_tok_snap is not None:
                origin_tok_snap.cancel("shutdown")
            self._detach_task_hooks(task)
            return {"ok": False, "ignored": "stopping", "seq_id": cur_seq}
        if not eff_silent:
            self._sync_hud(
                event_state="mic_disconnected",
                only_if_seq=cur_seq,
                skip_if_capture_busy=True,
            )
            self.platform.beep("error")
        return {"ok": True, "seq_id": cur_seq}

    def _build_summary(
        self,
        seq_id: int,
        res: PipelineResult,
        *,
        dry_run: bool = False,
        recorder_lost: bool = False,
        recovery_count: int = 0,
        recovery_gap_ms: int = 0,
        audio_error: str | None = None,
        rec_start_ms: int | None = None,
        startup_first_byte_ms: int | None = None,
        startup_deadzone_ms: int | None = None,
        startup_nonzero_timeout: bool = False,
        startup_reopen_count: int = 0,
    ) -> dict[str, Any]:
        eff_audio_err = str(getattr(self.platform, "last_audio_error", "") or "") if audio_error is None else audio_error
        return build_pipeline_summary(
            seq_id,
            res,
            dry_run=dry_run,
            recorder_lost=recorder_lost,
            recovery_count=recovery_count,
            recovery_gap_ms=recovery_gap_ms,
            audio_error=eff_audio_err,
            rec_start_ms=rec_start_ms,
            startup_first_byte_ms=startup_first_byte_ms,
            startup_deadzone_ms=startup_deadzone_ms,
            startup_nonzero_timeout=startup_nonzero_timeout,
            startup_reopen_count=startup_reopen_count,
            redact_fn=self._redact_str,
        )

    def _is_terminal_window(self, win: ForegroundWindow) -> bool:
        if (checker := getattr(self.platform, "is_allowed_terminal", None)) is not None:
            return bool(checker(win))
        return is_terminal_window(win)

    def _is_wayland_platform(self) -> bool:
        sess = getattr(self.platform, "session", None)
        return getattr(sess, "kind", "") == "wayland"

    def _should_yield_hotkey(self, win: ForegroundWindow) -> str | None:
        hk = self.cfg.hotkey
        if hk.ignore_apps and match_app_patterns(win, hk.ignore_apps):
            return "ignored_app"
        if hk.yield_remote_desktop and is_remote_client_window(win):
            return "remote_client"
        return None

    def _handle_capture_failure(
        self,
        cur_seq: int,
        exc: Exception,
        *,
        eff_silent: bool,
        restore_main_if_needed: bool,
        sync_main_if_silent: bool = False,
        clear_recording: bool = False,
        clear_stopping: bool = False,
        startup_reopen_count: int = 0,
    ) -> dict[str, Any]:
        err, err_reason, err_hud_state, err_hud_dur, err_hud_text = classify_capture_error(
            exc,
            self._redact,
            lang=_resolve_effective_ui_language(self.cfg, env=self.env, platform=self.platform),
        )
        with self._lock:
            still_cur = True
            if clear_recording:
                still_cur = self._recording_active and self._recording_seq_id == cur_seq
                if still_cur:
                    self._clear_recording_state_locked()
            if clear_stopping:
                self._capture_phase = "idle"
                self._stopping_capture = False
                self._stopping_silent_hud = False
            lr: dict[str, Any] = {
                "seq_id": cur_seq,
                "ok": False,
                "error": err,
                "delivery_status": "undelivered_unrecoverable",
            }
            if err_reason:
                lr["skipped_reason"] = err_reason
            raw_reopen = getattr(exc, "startup_reopen_count", 0)
            exc_reopen = (
                raw_reopen
                if isinstance(raw_reopen, int) and not isinstance(raw_reopen, bool) and raw_reopen > 0
                else 0
            )
            passed_reopen = (
                startup_reopen_count
                if isinstance(startup_reopen_count, int)
                and not isinstance(startup_reopen_count, bool)
                and startup_reopen_count > 0
                else 0
            )
            eff_reopen = max(exc_reopen, passed_reopen)
            if eff_reopen > 0:
                lr["startup_reopen_count"] = eff_reopen
            lr_snap = self._record_result_locked(lr)
            err_state = self._recompute_state_locked()
        self._append_diag(lr_snap)
        if still_cur:
            self._dismiss_initial_silence_toast(cur_seq)
        if still_cur and not eff_silent:
            self._sync_hud(
                event_state=err_hud_state,
                event_text=err_hud_text,
                event_duration_ms=err_hud_dur,
                only_if_seq=cur_seq,
                skip_if_capture_busy=True,
            )
        elif still_cur and eff_silent and sync_main_if_silent:
            self._sync_hud(skip_if_capture_busy=True)
        if not eff_silent:
            self.platform.beep("error")
        out_err: dict[str, Any] = {"ok": False, "error": err, "state": err_state, "seq_id": cur_seq}
        if err_reason:
            out_err["skipped_reason"] = err_reason
        return out_err

    def _start_gate_reason(self, win: ForegroundWindow) -> str | None:
        if (yielded := self._should_yield_hotkey(win)) is not None:
            return yielded
        scope = (self.cfg.hotkey.scope or "all").strip().lower()
        if scope == "all":
            return None
        cat = classify_window_category(win, is_terminal=self._is_terminal_window)
        if cat == "terminal" or (scope == "coding" and cat == "coding_gui"):
            return None
        return "non_terminal" if scope == "terminals" else "out_of_scope"

    # ------------------------------------------------------------------
    # Single-owner serial capture_lane & zero-I/O startup cancellation
    # ------------------------------------------------------------------

    def _ensure_capture_lane_locked(self) -> None:
        if self._capture_thread is None or not self._capture_thread.is_alive():
            th = threading.Thread(
                target=self._capture_lane_loop,
                name="avi-capture-lane",
                daemon=True,
            )
            th.start()
            self._capture_thread = th

    def _finish_capture_cmd(
        self,
        cmd: _CaptureCommand,
        resp: dict[str, Any] | None,
        exc: Exception | None = None,
    ) -> None:
        cmd.result = resp
        cmd.exc = exc
        if cmd.conn is not None:
            reply_obj = resp if resp is not None else {"ok": False, "error": self._redact(exc) if exc else "internal error"}
            try:
                self._send_control_reply(cmd.conn, reply_obj)
            finally:
                try:
                    cmd.conn.close()
                except OSError:
                    pass
                cmd.conn = None
        if cmd.done_evt is not None:
            cmd.done_evt.set()

    def _capture_lane_loop(self) -> None:
        while True:
            cmd: _CaptureCommand | None = None
            drained: list[_CaptureCommand] = []
            with self._capture_cv:
                while not self._capture_q and not self._stop_evt.is_set():
                    self._capture_cv.wait()
                if self._stop_evt.is_set():
                    while self._capture_q:
                        drained.append(self._capture_q.popleft())
                    break
                cmd = self._capture_q.popleft()
            if cmd is None:
                continue
            try:
                resp: dict[str, Any] | None = None
                if cmd.kind == "trigger":
                    resp = self._exec_trigger_on_lane(**cmd.payload)
                elif cmd.kind == "cancel":
                    resp = self._exec_cancel_on_lane(**cmd.payload)
                elif cmd.kind == "recorder_lost":
                    resp = self._exec_recorder_lost_on_lane(**cmd.payload)
                elif cmd.kind == "shim_disconnected":
                    resp = self._exec_shim_disconnected_on_lane(**cmd.payload)
                elif cmd.kind == "control_ipc":
                    resp = self._exec_control_ipc_on_lane(cmd.payload)
                self._finish_capture_cmd(cmd, resp)
            except OperationCancelled:
                with self._lock:
                    st_now, seq_now = self.state, self.seq_id
                self._finish_capture_cmd(
                    cmd,
                    {"ok": False, "ignored": "stopping" if self._stop_evt.is_set() else "cancelled", "state": st_now, "seq_id": seq_now},
                )
            except Exception as exc:
                self._finish_capture_cmd(cmd, None, exc)
        for pcmd in drained:
            self._finish_capture_cmd(pcmd, {"ok": False, "error": "daemon stopping"})

    def _enqueue_capture_cmd(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        wait: bool,
        conn: socket.socket | None = None,
        enforce_queue_limit: bool = False,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        if wait and threading.current_thread() is self._capture_thread:
            if kind == "trigger":
                return True, self._exec_trigger_on_lane(**payload), ""
            if kind == "cancel":
                return True, self._exec_cancel_on_lane(**payload), ""
            if kind == "recorder_lost":
                return True, self._exec_recorder_lost_on_lane(**payload), ""
            if kind == "shim_disconnected":
                return True, self._exec_shim_disconnected_on_lane(**payload), ""
            if kind == "control_ipc":
                return True, self._exec_control_ipc_on_lane(payload), ""
        done_evt = threading.Event() if wait else None
        cmd = _CaptureCommand(kind=kind, payload=payload, conn=conn, done_evt=done_evt)
        with self._capture_cv:
            if self._stop_evt.is_set():
                return (
                    False,
                    {"ok": False, "ignored": "stopping", "state": self.state, "seq_id": self.seq_id},
                    "daemon stopping",
                )
            if enforce_queue_limit and len(self._capture_q) >= self._CTRL_TRIGGER_QUEUE_MAXLEN:
                return False, None, "control queue full"
            try:
                self._ensure_capture_lane_locked()
            except Exception as exc:
                return False, None, self._redact(exc)
            self._capture_q.append(cmd)
            self._capture_cv.notify()
        if wait:
            assert done_evt is not None
            done_evt.wait()
            if cmd.exc is not None:
                raise cmd.exc
            return True, cmd.result, ""
        return True, None, ""

    def _advance_last_trigger_ts_locked(self, ts: float) -> None:
        if ts > self._last_trigger_ts:
            self._last_trigger_ts = ts

    def _capture_lightweight_origin_window(
        self,
        *,
        timeout_sec: float = 1.0,
        cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        """Capture lightweight foreground window identity synchronously before startup/reply."""
        if cancel_token is not None and cancel_token.is_cancelled():
            return ForegroundWindow(origin_drifted=True)
        dl = deadline_after(max(0.05, float(timeout_sec)), clock=time.monotonic)
        try:
            capture_lw = getattr(self.platform, "capture_lightweight_origin", None)
            if callable(capture_lw):
                sampled = capture_lw(deadline=dl, cancel_token=cancel_token)
            else:
                sampled = self.platform.get_foreground_window()
        except (Exception, OperationCancelled):
            return ForegroundWindow(origin_drifted=True)
        if sampled is None or sampled.origin_drifted or not _has_window_identity(sampled):
            return ForegroundWindow(origin_drifted=True)
        return sampled

    @staticmethod
    def _ptt_cancel_matches_start(
        *,
        cancel_from_hotkey: bool,
        cancel_shim_id: int,
        cancel_expected_seq: int | None,
        start_seq: int,
        start_action: str,
        start_shim_id: int,
    ) -> bool:
        if cancel_expected_seq is not None and cancel_expected_seq != start_seq:
            return False
        if cancel_from_hotkey:
            if start_action != "ptt_start":
                return False
            if cancel_shim_id > 0 and start_shim_id > 0 and cancel_shim_id != start_shim_id:
                return False
        return True

    def _enqueue_or_fast_cancel_startup(
        self,
        *,
        kind: str,
        payload: dict[str, Any],
        wait: bool,
        conn: socket.socket | None = None,
        enforce_queue_limit: bool = False,
        seq_id: int | None = None,
        silent_hud: bool = False,
        only_inflight: bool = False,
        is_ptt_cancel: bool = False,
        ptt_from_hotkey: bool = False,
        ptt_shim_id: int = 0,
        arrival_ts: float,
    ) -> tuple[bool, bool, _StartupCancelWaiter | None, dict[str, Any] | None, str]:
        """Atomically arbitrate active startup cancellation OR FIFO enqueue under one ``_capture_cv`` hold.

        Both ``mark_cancelled()`` and ``try_commit()`` execute under ``self._lock`` (``_capture_cv``)
        so a cancel that loses to ``try_commit()`` immediately appends to ``_capture_q`` in the same
        critical section with zero re-lock reordering window. Platform abort hooks fire outside the lock.
        """
        if wait and threading.current_thread() is self._capture_thread:
            ok, resp, err = self._enqueue_capture_cmd(
                kind, payload, wait=True, conn=conn, enforce_queue_limit=enforce_queue_limit
            )
            return ok, False, None, resp, err

        done_evt = threading.Event() if wait else None
        cmd = _CaptureCommand(kind=kind, payload=payload, conn=conn, done_evt=done_evt)
        waiter: _StartupCancelWaiter | None = None
        cancel_events: list[threading.Event] = []
        cancel_hooks: list[Callable[[], None]] = []

        with self._capture_cv:
            if self._stop_evt.is_set():
                return (
                    False,
                    False,
                    None,
                    {"ok": False, "ignored": "stopping", "state": self.state, "seq_id": self.seq_id},
                    "daemon stopping",
                )
            can_try_fast = (
                not only_inflight
                and not self._capture_q
                and self._capture_phase == "starting"
                and self._startup_session is not None
                and self._startup_session.cancel_winner is None
            )
            if can_try_fast:
                cand_sess = self._startup_session
                assert cand_sess is not None
                if is_ptt_cancel:
                    matched = self._ptt_cancel_matches_start(
                        cancel_from_hotkey=ptt_from_hotkey,
                        cancel_shim_id=ptt_shim_id,
                        cancel_expected_seq=seq_id,
                        start_seq=cand_sess.seq_id,
                        start_action=cand_sess.trigger_action,
                        start_shim_id=cand_sess.shim_instance_id,
                    )
                else:
                    matched = seq_id is None or seq_id == cand_sess.seq_id
                if matched:
                    did_cancel, cancel_events, cancel_hooks = cand_sess.startup_tok.mark_cancelled(
                        "cancelled"
                    )
                    if did_cancel:
                        waiter = _StartupCancelWaiter(
                            silent_hud=silent_hud,
                            show_cancelled_toast=not is_ptt_cancel,
                            is_ptt_cancel=is_ptt_cancel,
                            arrival_ts=arrival_ts,
                            conn=conn,
                            sync=wait,
                        )
                        cand_sess.cancel_winner = waiter
            if waiter is None:
                if enforce_queue_limit and len(self._capture_q) >= self._CTRL_TRIGGER_QUEUE_MAXLEN:
                    return False, False, None, None, "control queue full"
                try:
                    self._ensure_capture_lane_locked()
                except Exception as exc:
                    return False, False, None, None, self._redact(exc)
                self._capture_q.append(cmd)
                self._capture_cv.notify()

        if waiter is not None:
            CancelToken.fire_cancel_callbacks(cancel_events, cancel_hooks)
            return True, True, waiter, None, ""

        if wait:
            assert done_evt is not None
            done_evt.wait()
            if cmd.exc is not None:
                raise cmd.exc
            return True, False, None, cmd.result, ""
        return True, False, None, None, ""

    def _enqueue_trigger_cmd(
        self,
        action: str,
        window: ForegroundWindow | None = None,
        *,
        no_paste: bool = False,
        silent_hud: bool = False,
        loopback: bool = False,
        from_hotkey: bool = False,
        desktop_hotkey: bool = False,
        expected_seq_id: int | None = None,
        shim_instance_id: int = 0,
        stop_reason: str = "",
        wait: bool = True,
    ) -> dict[str, Any]:
        arrival_ts = self.clock_fn()
        payload: dict[str, Any] = {
            "action": action,
            "window": window,
            "no_paste": no_paste,
            "silent_hud": silent_hud,
            "loopback": loopback,
            "from_hotkey": from_hotkey,
            "desktop_hotkey": desktop_hotkey,
            "expected_seq_id": expected_seq_id,
            "shim_instance_id": shim_instance_id,
            "stop_reason": stop_reason,
            "arrival_ts": arrival_ts,
        }
        if action == "ptt_cancel":
            ok, hit, waiter, resp, err = self._enqueue_or_fast_cancel_startup(
                kind="trigger",
                payload=payload,
                wait=wait,
                seq_id=expected_seq_id,
                silent_hud=bool(silent_hud),
                is_ptt_cancel=True,
                ptt_from_hotkey=bool(from_hotkey or desktop_hotkey),
                ptt_shim_id=int(shim_instance_id or 0),
                arrival_ts=arrival_ts,
            )
            if hit:
                if wait and waiter is not None and waiter.done_evt is not None:
                    waiter.done_evt.wait()
                    return (
                        waiter.result
                        if waiter.result is not None
                        else {"ok": False, "ignored": "stopping", "state": self.state, "seq_id": self.seq_id}
                    )
                return {"ok": True, "queued": True}
            if not ok:
                return resp if resp is not None else {"ok": False, "error": err or "daemon stopping"}
            return resp if resp is not None else {"ok": True, "queued": True}
        ok, resp, err = self._enqueue_capture_cmd("trigger", payload, wait=wait)
        if not ok:
            return resp if resp is not None else {"ok": False, "error": err or "daemon stopping"}
        return resp if resp is not None else {"ok": True, "queued": True}

    def _pop_queued_head_cancel_locked(
        self,
        cur_seq: int,
        *,
        start_action: str = "",
        start_shim_id: int = 0,
    ) -> _CaptureCommand | None:
        if not self._capture_q:
            return None
        head = self._capture_q[0]
        if head.kind == "cancel":
            if bool(head.payload.get("only_inflight")):
                return None
            head_seq = head.payload.get("seq_id")
            if head_seq is None or head_seq == cur_seq:
                return self._capture_q.popleft()
            return None
        if head.kind == "trigger" and head.payload.get("action") == "ptt_cancel":
            if self._ptt_cancel_matches_start(
                cancel_from_hotkey=bool(head.payload.get("from_hotkey") or head.payload.get("desktop_hotkey")),
                cancel_shim_id=int(head.payload.get("shim_instance_id") or 0),
                cancel_expected_seq=head.payload.get("expected_seq_id"),
                start_seq=cur_seq,
                start_action=start_action,
                start_shim_id=start_shim_id,
            ):
                return self._capture_q.popleft()
        return None

    def _finish_aborted_startup(
        self,
        sess: _StartupSession,
        cur_seq: int,
        eff_silent: bool,
        origin_tok: CancelToken | None,
        *,
        rec_started: bool,
    ) -> dict[str, Any]:
        self._cancel_startup_hud_timer()
        self._cancel_max_duration_timer()
        self._dismiss_initial_silence_toast(cur_seq, clear_timed=True)
        if origin_tok is not None:
            origin_tok.cancel("shutdown" if self._stop_evt.is_set() else "cancelled")
        self._cancel_remote_prefetch(seq_id=cur_seq)
        if rec_started:
            try:
                self.platform.cancel_recording()
            except Exception:
                pass
        with self._lock:
            winner = sess.cancel_winner
            is_shutdown = self._stop_evt.is_set() or sess.startup_tok.reason == "shutdown"
            if self._recording_active and self._recording_seq_id == cur_seq:
                self._clear_recording_state_locked()
            elif self._startup_session is sess:
                self._capture_phase = "idle"
                self._startup_session = None
                self._startup_hud_shown = False
                self._startup_hud_text = ""
            if is_shutdown:
                stop_st = self._recompute_state_locked()
                final_seq = self.seq_id
            else:
                self.seq_id += 1
                final_seq = self.seq_id
                self._rec_seq_id = final_seq
                cancel_ts = (
                    winner.arrival_ts
                    if (winner is not None and winner.arrival_ts is not None)
                    else sess.arrival_ts
                )
                self._advance_last_trigger_ts_locked(cancel_ts)
                resume_state = self._recompute_state_locked()
        if is_shutdown:
            if winner is not None:
                winner.resolve(
                    {"ok": False, "ignored": "stopping", "state": stop_st, "seq_id": final_seq},
                    self._send_control_reply,
                )
            return {"ok": False, "ignored": "stopping", "state": stop_st, "seq_id": cur_seq}
        cancel_silent = bool(eff_silent or (winner.silent_hud if winner is not None else False))
        show_toast = bool(winner.show_cancelled_toast) if winner is not None else True
        is_ptt_winner = bool(winner.is_ptt_cancel) if winner is not None else False
        if not cancel_silent:
            resume_state = self._sync_hud(
                clear_toast_on_main_enter=True,
                event_state=("cancelled" if show_toast else ""),
                skip_if_capture_busy=True,
            )
            self.platform.beep("error")
        elif not eff_silent:
            resume_state = self._sync_hud(skip_if_capture_busy=True)
        if winner is not None:
            winner_resp = (
                {"ok": True, "state": resume_state, "seq_id": final_seq}
                if is_ptt_winner
                else {
                    "ok": True,
                    "cancelled_recording": cur_seq,
                    "cancelled_ids": [cur_seq],
                    "committed_ids": [],
                    "state": resume_state,
                    "seq_id": final_seq,
                }
            )
            winner.resolve(winner_resp, self._send_control_reply)
        return {"ok": False, "ignored": "cancelled", "state": resume_state, "seq_id": cur_seq}

    def handle_trigger(
        self,
        action: str,
        window: ForegroundWindow | None = None,
        *,
        no_paste: bool = False,
        silent_hud: bool = False,
        loopback: bool = False,
        from_hotkey: bool = False,
        desktop_hotkey: bool = False,
        expected_seq_id: int | None = None,
        shim_instance_id: int = 0,
    ) -> dict[str, Any]:
        return self._enqueue_trigger_cmd(
            action,
            window,
            no_paste=no_paste,
            silent_hud=silent_hud,
            loopback=loopback,
            from_hotkey=from_hotkey,
            desktop_hotkey=desktop_hotkey,
            expected_seq_id=expected_seq_id,
            shim_instance_id=shim_instance_id,
            wait=True,
        )

    def _exec_trigger_on_lane(
        self,
        action: str,
        window: ForegroundWindow | None = None,
        *,
        no_paste: bool = False,
        silent_hud: bool = False,
        loopback: bool = False,
        from_hotkey: bool = False,
        desktop_hotkey: bool = False,
        expected_seq_id: int | None = None,
        shim_instance_id: int = 0,
        stop_reason: str = "",
        arrival_ts: float | None = None,
    ) -> dict[str, Any]:
        eff_arrival = self.clock_fn() if arrival_ts is None else arrival_ts
        eff_from_hotkey = bool(from_hotkey or desktop_hotkey)
        had_explicit_window = window is not None
        eff_debounce_ms = (
            max(self.cfg.hotkey.debounce_ms, 350)
            if desktop_hotkey
            else self.cfg.hotkey.debounce_ms
        )
        if (
            desktop_hotkey
            and window is None
            and action in ("toggle", "ptt_start")
            and not no_paste
            and not self._is_wayland_platform()
        ):
            with self._lock:
                should_probe_fg = (
                    not self._stop_evt.is_set()
                    and not self._recording_active
                    and expected_seq_id is None
                    and (eff_arrival - self._last_trigger_ts) * 1000.0 >= eff_debounce_ms
                )
            if should_probe_fg:
                window = self._capture_lightweight_origin_window()

        event_shim_id = (
            int(shim_instance_id)
            if isinstance(shim_instance_id, int)
            and not isinstance(shim_instance_id, bool)
            and shim_instance_id > 0
            else 0
        )
        start_origin_shim_id = (
            event_shim_id
            if event_shim_id > 0
            else (
                self._current_platform_shim_instance_id()
                if action in ("toggle", "ptt_start")
                else 0
            )
        )
        queued_head_cancel: _CaptureCommand | None = None
        startup_sess: _StartupSession | None = None
        origin_tok: CancelToken | None = None
        origin_probe_snap: _OriginWindowProbe | None = None
        origin_tok_snap: CancelToken | None = None
        origin_shim_id_snap: int = 0
        auto_stop_start_ts: float = eff_arrival
        if (
            action in ("toggle", "ptt_start")
            and self._oauth_hot_reload_enabled
            and self._is_codex_cli_single_hop_asr()
            and self.cfg.asr.canonical_provider() == "auto"
        ):
            try:
                self._maybe_hot_reload_oauth_refiner(allow_codex_probe=False)
            except Exception:
                pass
        with self._lock:
            if self._stop_evt.is_set():
                return {"ok": False, "ignored": "stopping", "state": self.state, "seq_id": self.seq_id}
            if expected_seq_id is not None and (not self._recording_active or self._recording_seq_id != expected_seq_id):
                return {"ok": False, "ignored": "stale_seq", "state": self.state, "seq_id": self.seq_id}
            eff_no_paste, eff_silent = bool(no_paste), bool(silent_hud)
            if expected_seq_id is None and action in ("toggle", "ptt_start") and (eff_arrival - self._last_trigger_ts) * 1000.0 < eff_debounce_ms:
                return {"ok": False, "ignored": "debounced", "state": self.state, "seq_id": self.seq_id}
            if self._try_absorb_recent_stop_locked(
                action=action,
                expected_seq_id=expected_seq_id,
                eff_arrival=eff_arrival,
            ):
                return {"ok": True, "ignored": "already_stopped", "state": self.state, "seq_id": self.seq_id}
            wayland_scope_blocked = False
            if (
                action in ("toggle", "ptt_start")
                and not self._recording_active
                and not eff_no_paste
                and (eff_from_hotkey or had_explicit_window)
            ):
                cand_win = window if window is not None else ForegroundWindow()
                scope_val = (self.cfg.hotkey.scope or "all").strip().lower()
                if (
                    desktop_hotkey
                    and self._is_wayland_platform()
                    and scope_val != "all"
                    and not (cand_win.tmux_pane and cand_win.tmux_socket)
                ):
                    wayland_scope_blocked = True
                elif (blocked := self._start_gate_reason(cand_win)) is not None:
                    return {
                        "ok": False,
                        "ignored": blocked,
                        "state": self.state,
                        "seq_id": self.seq_id,
                    }
            resume_state = "idle"
            cancelled_rec_seq = -1
            started_silent = False
            if wayland_scope_blocked:
                cur_state, cur_seq = self.state, self.seq_id
                self._advance_last_trigger_ts_locked(eff_arrival)
                mode = "wayland_scope_unsupported"
            elif action == "ptt_cancel":
                if not self._recording_active:
                    return {"ok": True, "state": self.state, "seq_id": self.seq_id}
                if not self._ptt_cancel_matches_start(
                    cancel_from_hotkey=eff_from_hotkey,
                    cancel_shim_id=int(shim_instance_id or 0),
                    cancel_expected_seq=expected_seq_id,
                    start_seq=self._recording_seq_id,
                    start_action=self._recording_trigger_action,
                    start_shim_id=self._recording_shim_id,
                ):
                    return {
                        "ok": True,
                        "ignored": "not_matching_ptt",
                        "state": self.state,
                        "seq_id": self.seq_id,
                    }
                (
                    cancelled_rec_seq,
                    cur_seq,
                    started_silent,
                    eff_silent,
                    origin_tok_snap,
                    resume_state,
                ) = self._cancel_active_recording_locked(
                    eff_arrival=eff_arrival,
                    silent_hud=silent_hud,
                )
                mode = "cancel"
            elif action in ("toggle", "ptt_start") and not self._recording_active:
                if self._codex_audio_paused_by_oauth:
                    cur_state, cur_seq = self.state, self.seq_id
                    self._advance_last_trigger_ts_locked(eff_arrival)
                    mode = "preflight_oauth_paused"
                elif eff_from_hotkey and not self._asr_key_ready:
                    cur_state, cur_seq = self.state, self.seq_id
                    self._advance_last_trigger_ts_locked(eff_arrival)
                    mode = "preflight_missing_key"
                elif (
                    self._inflight_or_queued_count_locked() >= MAX_PENDING_UTTERANCES
                    or self._raw_pending_count_locked() >= MAX_PENDING_UTTERANCES * 2
                ):
                    cur_state, cur_seq = self.state, self.seq_id
                    mode = "queue_full"
                else:
                    cur_seq = self._reset_recording_session_counters_locked(
                        window=window,
                        no_paste=no_paste,
                        silent_hud=silent_hud,
                        loopback=loopback,
                    )
                    rec_shim_id = (
                        int(shim_instance_id or 0)
                        if (eff_from_hotkey and action == "ptt_start")
                        else 0
                    )
                    queued_head_cancel = self._pop_queued_head_cancel_locked(
                        cur_seq,
                        start_action=action,
                        start_shim_id=rec_shim_id,
                    )
                    if queued_head_cancel is not None:
                        self.seq_id += 1
                        final_cancel_seq = self.seq_id
                        self._rec_seq_id = final_cancel_seq
                        raw_hc_ts = queued_head_cancel.payload.get("arrival_ts")
                        eff_hc_ts = float(raw_hc_ts) if raw_hc_ts is not None else eff_arrival
                        self._advance_last_trigger_ts_locked(max(eff_arrival, eff_hc_ts))
                        self._clear_recording_state_locked()
                        resume_state = self._recompute_state_locked()
                        mode = "head_cancelled"
                    else:
                        startup_tok = CancelToken()
                        startup_sess = _StartupSession(
                            seq_id=cur_seq,
                            startup_tok=startup_tok,
                            silent_hud=eff_silent,
                            trigger_action=action,
                            shim_instance_id=rec_shim_id,
                            arrival_ts=eff_arrival,
                        )
                        origin_tok = CancelToken()
                        self._capture_phase = "starting"
                        self._startup_session = startup_sess
                        self._startup_hud_shown = False
                        self._origin_cancel_token = origin_tok
                        self._recording_active = True
                        self._recording_seq_id = cur_seq
                        self._recording_trigger_action = action
                        self._recording_shim_id = rec_shim_id
                        self._recording_origin_shim_id = start_origin_shim_id
                        self._advance_last_trigger_ts_locked(eff_arrival)
                        self._recompute_state_locked()
                        mode = "start"
            elif action in ("toggle", "ptt_stop") and self._recording_active:
                cur_seq = self._recording_seq_id
                eff_no_paste = bool(no_paste or self._cur_no_paste)
                started_silent = self._cur_silent_hud
                eff_silent = bool(silent_hud or started_silent)
                rec_cnt, rec_gap = self._rec_recovery_count, self._rec_recovery_gap_ms
                rec_start_ms = self._rec_start_ms
                startup_fb_ms = self._rec_startup_first_byte_ms
                startup_dz_ms = self._rec_startup_deadzone_ms
                startup_nz_to = self._rec_startup_nonzero_timeout
                startup_reopen_cnt = self._rec_startup_reopen_count
                origin_probe_snap = self._origin_probe
                origin_tok_snap = self._origin_cancel_token
                origin_shim_id_snap = self._recording_origin_shim_id
                win_snap = self._origin_win
                self._clear_recording_state_locked()
                self._capture_phase = "stopping"
                self._stopping_capture = True
                self._stopping_silent_hud = eff_silent
                if expected_seq_id is None:
                    self._advance_last_trigger_ts_locked(eff_arrival)
                else:
                    auto_stop_start_ts = min(eff_arrival, self.clock_fn())
                self._recompute_state_locked()
                mode = "stop"
            else:
                return {"ok": True, "state": self.state, "seq_id": self.seq_id}

        if mode in (
            "wayland_scope_unsupported",
            "preflight_oauth_paused",
            "preflight_missing_key",
            "queue_full",
        ):
            return self._finish_rejected_trigger_on_lane(
                mode=mode,
                cur_state=cur_state,
                cur_seq=cur_seq,
                eff_silent=eff_silent,
            )

        if mode == "head_cancelled":
            assert queued_head_cancel is not None
            return self._finish_head_cancelled_trigger_on_lane(
                queued_head_cancel=queued_head_cancel,
                cur_seq=cur_seq,
                final_cancel_seq=final_cancel_seq,
                eff_silent=eff_silent,
                resume_state=resume_state,
            )

        if mode == "cancel":
            resume_state = self._teardown_cancelled_recording_on_lane(
                cancelled_rec_seq=cancelled_rec_seq,
                origin_tok=origin_tok_snap,
                eff_silent=eff_silent,
                started_silent=started_silent,
                resume_state=resume_state,
                show_cancelled_toast=False,
            )
            return {"ok": True, "state": resume_state, "seq_id": cur_seq}

        if mode == "start":
            assert startup_sess is not None and origin_tok is not None
            return self._exec_trigger_start_on_lane(
                startup_sess=startup_sess,
                origin_tok=origin_tok,
                cur_seq=cur_seq,
                window=window,
                eff_no_paste=eff_no_paste,
                eff_silent=eff_silent,
                loopback=loopback,
            )

        return self._exec_trigger_stop_on_lane(
            cur_seq=cur_seq,
            expected_seq_id=expected_seq_id,
            auto_stop_start_ts=auto_stop_start_ts,
            stop_reason=stop_reason,
            eff_no_paste=eff_no_paste,
            eff_silent=eff_silent,
            started_silent=started_silent,
            rec_cnt=rec_cnt,
            rec_gap=rec_gap,
            origin_probe_snap=origin_probe_snap,
            origin_tok_snap=origin_tok_snap,
            origin_shim_id_snap=origin_shim_id_snap,
            win_snap=win_snap,
            rec_start_ms=rec_start_ms,
            startup_first_byte_ms=startup_fb_ms,
            startup_deadzone_ms=startup_dz_ms,
            startup_nonzero_timeout=startup_nz_to,
            startup_reopen_count=startup_reopen_cnt,
        )

    def _try_absorb_recent_stop_locked(
        self,
        *,
        action: str,
        expected_seq_id: int | None,
        eff_arrival: float,
    ) -> bool:
        if action != "toggle" or self._recording_active:
            return False
        lost_start_ts = (
            self._recorder_lost_start_ts
            if self._recorder_lost_start_ts > -1e8
            and self._recorder_lost_start_ts <= self._recorder_lost_ts
            else self._recorder_lost_ts
        )
        if (
            self._rec_seq_id == self._recorder_lost_seq
            and not self._recorder_lost_stop_absorbed
            and (
                self._is_seq_inflight_locked(self._recorder_lost_seq)
                or lost_start_ts <= eff_arrival < self._recorder_lost_ts + 1.5
            )
        ):
            self._recorder_lost_stop_absorbed = True
            return True
        auto_start_ts = (
            self._auto_stop_start_ts
            if self._auto_stop_start_ts > -1e8
            and self._auto_stop_start_ts <= self._auto_stop_ts
            else self._auto_stop_ts
        )
        if (
            expected_seq_id is None
            and self._rec_seq_id == self._auto_stop_seq
            and not self._auto_stop_absorbed
            and auto_start_ts <= eff_arrival < self._auto_stop_ts + 1.5
        ):
            self._auto_stop_absorbed = True
            return True
        return False

    def _cancel_active_recording_locked(
        self,
        *,
        eff_arrival: float,
        silent_hud: bool,
    ) -> tuple[int, int, bool, bool, CancelToken | None, str]:
        started_silent = self._cur_silent_hud
        eff_silent = bool(silent_hud or started_silent)
        cancelled_rec_seq = self._recording_seq_id
        origin_tok_snap = self._origin_cancel_token
        self._clear_recording_state_locked()
        self.seq_id += 1
        cur_seq = self.seq_id
        self._rec_seq_id = cur_seq
        self._advance_last_trigger_ts_locked(eff_arrival)
        resume_state = self._recompute_state_locked()
        return (
            cancelled_rec_seq,
            cur_seq,
            started_silent,
            eff_silent,
            origin_tok_snap,
            resume_state,
        )

    def _reset_recording_session_counters_locked(
        self,
        *,
        window: ForegroundWindow | None,
        no_paste: bool,
        silent_hud: bool,
        loopback: bool,
    ) -> int:
        self._cur_no_paste, self._cur_silent_hud = bool(no_paste), bool(silent_hud)
        self._cur_loopback = bool(
            loopback
            or self.env.get("AGENT_VOICE_INPUT_WASAPI_LOOPBACK") == "1"
        )
        self._rec_recovery_count, self._rec_recovery_gap_ms = 0, 0
        self._rec_start_ms = None
        self._rec_startup_first_byte_ms = None
        self._rec_startup_deadzone_ms = None
        self._rec_startup_nonzero_timeout = False
        self._rec_startup_reopen_count = 0
        self._pending_recovery_toast_seq = -1
        self._pending_initial_silence_seq = -1
        self._pending_initial_silence_state = ""
        self._recorder_lost_seq, self._recorder_lost_ts, self._recorder_lost_stop_absorbed = (
            -1,
            -1e9,
            False,
        )
        self._recorder_lost_start_ts = -1e9
        self._auto_stop_seq, self._auto_stop_ts, self._auto_stop_absorbed = -1, -1e9, False
        self._auto_stop_start_ts = -1e9
        self._origin_win = window if window is not None else ForegroundWindow()
        self.seq_id += 1
        cur_seq = self.seq_id
        self._rec_seq_id = cur_seq
        return cur_seq

    def _teardown_cancelled_recording_on_lane(
        self,
        *,
        cancelled_rec_seq: int,
        origin_tok: CancelToken | None,
        eff_silent: bool,
        started_silent: bool,
        resume_state: str,
        show_cancelled_toast: bool,
    ) -> str:
        self._cancel_max_duration_timer()
        self._cancel_startup_hud_timer()
        eff_seq = cancelled_rec_seq if cancelled_rec_seq > 0 else None
        self._dismiss_initial_silence_toast(eff_seq, clear_timed=True)
        if origin_tok is not None:
            origin_tok.cancel("cancelled")
        self._cancel_remote_prefetch(seq_id=eff_seq)
        # Exit the recording main HUD slot before potentially blocking cancel_recording()
        # so native host-clock countdown toasts (macOS/Windows) dismiss immediately.
        if not eff_silent:
            resume_state = self._sync_hud(
                clear_toast_on_main_enter=True,
                event_state=("cancelled" if show_cancelled_toast else ""),
                skip_if_capture_busy=True,
            )
            self.platform.beep("error")
        elif not started_silent:
            resume_state = self._sync_hud(skip_if_capture_busy=True)
        self.platform.cancel_recording()
        with self._lock:
            resume_state = self._recompute_state_locked()
        return resume_state

    def _finish_rejected_trigger_on_lane(
        self,
        *,
        mode: str,
        cur_state: str,
        cur_seq: int,
        eff_silent: bool,
    ) -> dict[str, Any]:
        if mode == "wayland_scope_unsupported":
            if not eff_silent:
                lang_wl = _resolve_effective_ui_language(
                    self.cfg, env=self.env, platform=self.platform
                )
                wl_msg = format_hud_text("wayland_scope_unsupported", lang_wl)
                self._hud("wayland_scope_unsupported", text=wl_msg, clear_main=False)
                self.platform.beep("error")
            return {
                "ok": False,
                "ignored": "wayland_scope_unsupported",
                "state": cur_state,
                "seq_id": cur_seq,
            }
        if mode == "preflight_oauth_paused":
            if not eff_silent:
                lang_pf = _resolve_effective_ui_language(
                    self.cfg, env=self.env, platform=self.platform
                )
                pf_text = format_config_drift_hud_text(saved_for_retry=False, lang=lang_pf)
                self._hud("config_drift", text=pf_text, clear_main=False)
                self.platform.beep("error")
            return {
                "ok": False,
                "ignored": "config_drift",
                "error": _CODEX_AUDIO_OAUTH_PAUSED_REASON,
                "state": cur_state,
                "seq_id": cur_seq,
            }
        if mode == "preflight_missing_key":
            drifted = self._has_config_drifted()
            if not eff_silent:
                lang_pf = _resolve_effective_ui_language(
                    self.cfg, env=self.env, platform=self.platform
                )
                pf_state = "config_drift" if drifted else "missing_asr_key"
                pf_text = (
                    format_config_drift_hud_text(saved_for_retry=False, lang=lang_pf)
                    if drifted
                    else format_missing_asr_key_hud_text(lang=lang_pf)
                )
                self._hud(pf_state, text=pf_text, clear_main=False)
                self.platform.beep("error")
            return {
                "ok": False,
                "ignored": "config_drift" if drifted else "missing_asr_key",
                "state": cur_state,
                "seq_id": cur_seq,
            }
        if not eff_silent:
            self._hud("queue_full", clear_main=False)
            self.platform.beep("error")
        return {"ok": False, "ignored": "queue_full", "state": cur_state, "seq_id": cur_seq}

    def _finish_head_cancelled_trigger_on_lane(
        self,
        *,
        queued_head_cancel: _CaptureCommand,
        cur_seq: int,
        final_cancel_seq: int,
        eff_silent: bool,
        resume_state: str,
    ) -> dict[str, Any]:
        is_ptt_head = (
            queued_head_cancel.kind == "trigger"
            and queued_head_cancel.payload.get("action") == "ptt_cancel"
        )
        cancel_silent = bool(eff_silent or queued_head_cancel.payload.get("silent_hud"))
        self._dismiss_initial_silence_toast(cur_seq, clear_timed=True)
        if not cancel_silent:
            resume_state = self._sync_hud(
                clear_toast_on_main_enter=True,
                event_state=("cancelled" if not is_ptt_head else ""),
                skip_if_capture_busy=True,
            )
            self.platform.beep("error")
        head_resp = (
            {"ok": True, "state": resume_state, "seq_id": final_cancel_seq}
            if is_ptt_head
            else {
                "ok": True,
                "cancelled_recording": cur_seq,
                "cancelled_ids": [cur_seq],
                "committed_ids": [],
                "state": resume_state,
                "seq_id": final_cancel_seq,
            }
        )
        self._finish_capture_cmd(queued_head_cancel, head_resp)
        return {"ok": False, "ignored": "cancelled", "state": resume_state, "seq_id": cur_seq}

    def _flush_recording_start_feedback_on_lane(
        self,
        cur_seq: int,
        *,
        eff_silent: bool,
        eff_loopback: bool,
    ) -> None:
        if not eff_silent:
            self._sync_hud(clear_toast_on_main_enter=True)
        flush_rec_toast = False
        with self._hud_lock:
            flush_sil_state = ""
            with self._lock:
                if self._recording_active and self._recording_seq_id == cur_seq:
                    flush_rec_toast = (
                        self._pending_recovery_toast_seq == cur_seq and not eff_silent
                    )
                    self._pending_recovery_toast_seq = -1
                    if (
                        self._pending_initial_silence_seq == cur_seq
                        and not eff_silent
                        and not eff_loopback
                        and not flush_rec_toast
                    ):
                        flush_sil_state = self._pending_initial_silence_state
                    self._pending_initial_silence_seq = -1
                    self._pending_initial_silence_state = ""
            if flush_sil_state:
                self._emit_initial_silence_toast_unlocked(cur_seq, flush_sil_state)
        if flush_rec_toast:
            self._hud("audio_recovered", clear_main=False)
        if not eff_silent and not eff_loopback:
            self.platform.beep("start")

    def _exec_trigger_start_on_lane(
        self,
        *,
        startup_sess: _StartupSession,
        origin_tok: CancelToken,
        cur_seq: int,
        window: ForegroundWindow | None,
        eff_no_paste: bool,
        eff_silent: bool,
        loopback: bool,
    ) -> dict[str, Any]:
        startup_tok = startup_sess.startup_tok
        self._cancel_max_duration_timer()
        eff_loopback = bool(
            loopback
            or self.env.get("AGENT_VOICE_INPUT_WASAPI_LOOPBACK") == "1"
        )
        if not eff_silent:
            self._arm_startup_hud_timer(cur_seq, startup_tok, loopback=eff_loopback)
        if (
            not eff_no_paste
            and not self._is_wayland_platform()
            and (
                window is None
                or (not window.origin_drifted and not _has_window_identity(window))
            )
        ):
            window = self._capture_lightweight_origin_window(
                timeout_sec=1.0,
                cancel_token=startup_tok,
            )
            if startup_tok.is_cancelled():
                return self._finish_aborted_startup(
                    startup_sess,
                    cur_seq,
                    eff_silent,
                    origin_tok,
                    rec_started=False,
                )
            post_win_shim_id = self._current_platform_shim_instance_id()
            with self._lock:
                if self._recording_active and self._recording_seq_id == cur_seq:
                    self._origin_win = window
                    if self._recording_origin_shim_id == 0 and post_win_shim_id > 0:
                        self._recording_origin_shim_id = post_win_shim_id

        origin_grokbot_sel, origin_grokbot_checked = _capture_grokbot_origin_selection(
            window,
            home=getattr(self.tracker, "home", None),
            env=self.env,
        )

        prefetch_dispatched = False

        def _on_origin_resolved(
            win_now: ForegroundWindow,
            *,
            s_id: int = cur_seq,
            o_tok: CancelToken = origin_tok,
            is_lb: bool = eff_loopback,
        ) -> None:
            nonlocal prefetch_dispatched
            should_prefetch = False
            with self._lock:
                if (
                    not self._stop_evt.is_set()
                    and not o_tok.is_cancelled()
                    and self._recording_active
                    and self._recording_seq_id == s_id
                ):
                    self._origin_win = win_now
                    if (
                        not is_lb
                        and not win_now.origin_drifted
                        and not prefetch_dispatched
                    ):
                        prefetch_dispatched = True
                        should_prefetch = True
            if should_prefetch:
                self._maybe_prefetch_remote(win_now, seq_id=s_id)

        def _start_origin_probe() -> _OriginWindowProbe:
            probe = _OriginWindowProbe(
                self.platform,
                window,
                cur_seq,
                cancel_token=origin_tok,
                on_resolved=_on_origin_resolved,
                grokbot_home=getattr(self.tracker, "home", None),
                grokbot_env=self.env,
                initial_grokbot_selection=origin_grokbot_sel,
                initial_grokbot_checked=origin_grokbot_checked,
            )
            with self._lock:
                if self._recording_active and self._recording_seq_id == cur_seq:
                    self._origin_probe = probe
            return probe

        concurrent_probe = bool(getattr(self.platform, "_concurrent_origin_resolve", False))
        origin_probe: _OriginWindowProbe | None = (
            _start_origin_probe() if concurrent_probe else None
        )

        rec_started = False
        try:
            if loopback:
                self.platform.start_recording(
                    self.runtime_dir,
                    loopback=True,
                    seq_id=cur_seq,
                    cancel_token=startup_tok,
                )
            else:
                self.platform.start_recording(
                    self.runtime_dir,
                    seq_id=cur_seq,
                    cancel_token=startup_tok,
                )
            rec_started = True
            self._cancel_startup_hud_timer()
            live_rec_start_ms = max(
                0, int(round((self.clock_fn() - startup_sess.arrival_ts) * 1000.0))
            )
            snap_fb_ms, snap_dz_ms, snap_nz_to, snap_reopen_cnt = self._read_platform_startup_stats()
            post_start_shim_id = self._current_platform_shim_instance_id()
            committed = False
            stopping_after_commit = False
            stop_st = "idle"
            with self._lock:
                if startup_tok.try_commit():
                    committed = True
                    if self._stop_evt.is_set():
                        if self._recording_active and self._recording_seq_id == cur_seq:
                            self._clear_recording_state_locked()
                        stop_st = self._recompute_state_locked()
                        stopping_after_commit = True
                    else:
                        if self._recording_active and self._recording_seq_id == cur_seq:
                            self._capture_phase = "live"
                            self._startup_session = None
                            self._startup_hud_shown = False
                            self._startup_hud_text = ""
                            if self._recording_origin_shim_id == 0 and post_start_shim_id > 0:
                                self._recording_origin_shim_id = post_start_shim_id
                            self._rec_start_ms = live_rec_start_ms
                            self._rec_startup_first_byte_ms = snap_fb_ms
                            self._rec_startup_deadzone_ms = snap_dz_ms
                            self._rec_startup_nonzero_timeout = snap_nz_to
                            self._rec_startup_reopen_count = snap_reopen_cnt
            if not committed:
                return self._finish_aborted_startup(
                    startup_sess,
                    cur_seq,
                    eff_silent,
                    origin_tok,
                    rec_started=True,
                )
            if stopping_after_commit:
                self._cancel_max_duration_timer()
                origin_tok.cancel("shutdown")
                try:
                    self.platform.cancel_recording()
                except Exception:
                    pass
                return {"ok": False, "ignored": "stopping", "state": stop_st, "seq_id": cur_seq}

            self._flush_recording_start_feedback_on_lane(
                cur_seq,
                eff_silent=eff_silent,
                eff_loopback=eff_loopback,
            )
            self._arm_max_duration_timer(cur_seq)
            if origin_probe is None:
                origin_probe = _start_origin_probe()
            if origin_probe.is_ready and (win_ready := origin_probe.peek()) is not None:
                should_pref_now = False
                with self._lock:
                    if self._recording_active and self._recording_seq_id == cur_seq:
                        self._origin_win = win_ready
                        if (
                            not eff_loopback
                            and not win_ready.origin_drifted
                            and not prefetch_dispatched
                        ):
                            prefetch_dispatched = True
                            should_pref_now = True
                if should_pref_now:
                    self._maybe_prefetch_remote(win_ready, seq_id=cur_seq)
            self._maybe_hot_reload_oauth_refiner(allow_codex_probe=False)
            if self._acquire_asr_user():
                try:
                    if callable(asr_prep := getattr(self.asr_provider, "prepare_session", None)):
                        try:
                            asr_prep("")
                        except Exception:
                            pass
                finally:
                    self._release_asr_user()
            prep_ref = self._acquire_pinned_refiner()
            if prep_ref is not None:
                try:
                    if (
                        _may_run_stage2_refiner(self.cfg, prep_ref, self.asr_provider)
                        and (prep_fn := getattr(prep_ref, "prepare_session", None)) is not None
                    ):
                        try:
                            prep_fn("")
                        except Exception:
                            pass
                finally:
                    self._release_pinned_refiner(prep_ref)
            return {"ok": True, "state": "recording", "seq_id": cur_seq}
        except OperationCancelled:
            return self._finish_aborted_startup(
                startup_sess,
                cur_seq,
                eff_silent,
                origin_tok,
                rec_started=rec_started,
            )
        except Exception as exc:
            self._cancel_startup_hud_timer()
            self._cancel_max_duration_timer()
            with self._lock:
                aborted_on_exc = (
                    startup_tok.is_cancelled()
                    or not startup_tok.try_commit()
                    or getattr(exc, "reason_code", "") == "cancelled"
                )
            if aborted_on_exc:
                return self._finish_aborted_startup(
                    startup_sess,
                    cur_seq,
                    eff_silent,
                    origin_tok,
                    rec_started=rec_started,
                )
            origin_tok.cancel("cancelled")
            if rec_started:
                try:
                    self.platform.cancel_recording()
                except Exception:
                    pass
            with self._lock:
                had_startup_hud = self._startup_hud_shown
            return self._handle_capture_failure(
                cur_seq,
                exc,
                eff_silent=eff_silent,
                restore_main_if_needed=rec_started or had_startup_hud,
                clear_recording=True,
            )

    def _exec_trigger_stop_on_lane(
        self,
        *,
        cur_seq: int,
        expected_seq_id: int | None,
        auto_stop_start_ts: float,
        stop_reason: str = "",
        eff_no_paste: bool,
        eff_silent: bool,
        started_silent: bool,
        rec_cnt: int,
        rec_gap: int,
        origin_probe_snap: _OriginWindowProbe | None,
        origin_tok_snap: CancelToken | None,
        win_snap: ForegroundWindow,
        origin_shim_id_snap: int = 0,
        rec_start_ms: int | None = None,
        startup_first_byte_ms: int | None = None,
        startup_deadzone_ms: int | None = None,
        startup_nonzero_timeout: bool = False,
        startup_reopen_count: int = 0,
    ) -> dict[str, Any]:
        self._cancel_max_duration_timer()
        self._cancel_startup_hud_timer()
        is_max_dur_stop = (
            stop_reason == "max_duration"
            and not eff_silent
            and not self._stop_evt.is_set()
        )
        self._dismiss_initial_silence_toast(cur_seq, keep_max_dur_warn=is_max_dur_stop)
        stop_rec_lost = False
        if is_max_dur_stop:
            self._hud("max_duration", clear_main=False)
        if not self._stop_evt.is_set() and (not eff_silent or not started_silent):
            self._sync_hud()

        def _mark_auto_stop_done() -> None:
            if expected_seq_id is None:
                return
            done_ts = self.clock_fn()
            with self._lock:
                if self._rec_seq_id == cur_seq:
                    self._auto_stop_seq = cur_seq
                    self._auto_stop_start_ts = auto_stop_start_ts
                    self._auto_stop_ts = done_ts
                    self._auto_stop_absorbed = False

        try:
            raw_wav, src_used = (
                self.platform.stop_recording(drain=False)
                if stop_reason == "power_resume"
                else self.platform.stop_recording()
            )
            snap_audio_err = str(getattr(self.platform, "last_audio_error", "") or "")
            stop_rec_lost = bool(getattr(self.platform, "_last_stop_recorder_lost", False))
            if startup_deadzone_ms is None or startup_reopen_count <= 0:
                post_fb, post_dz, _, post_reopen = self._read_platform_startup_stats()
                if startup_first_byte_ms is None and post_fb is not None:
                    startup_first_byte_ms = post_fb
                if startup_deadzone_ms is None and post_dz is not None:
                    startup_deadzone_ms = post_dz
                if startup_reopen_count <= 0 and post_reopen > 0:
                    startup_reopen_count = post_reopen
            _mark_auto_stop_done()
            if not eff_silent and not self._stop_evt.is_set():
                self.platform.beep("stop")
        except Exception as exc:
            if origin_tok_snap is not None:
                origin_tok_snap.cancel("cancelled")
            if isinstance(exc, _ShimWriteTimeout) and exc.write_status == "not_sent":
                # Zero bytes reached the native shim, so stop_recording() restored the live
                # capture session for the current generation. Run a bounded cancel before
                # returning to idle so the native recorder cannot stay active after failure.
                try:
                    self.platform.cancel_recording(
                        deadline=time.monotonic() + _STOP_NOT_SENT_CANCEL_BUDGET_SEC
                    )
                except Exception:
                    pass
            _mark_auto_stop_done()
            return self._handle_capture_failure(
                cur_seq,
                exc,
                eff_silent=eff_silent,
                restore_main_if_needed=True,
                sync_main_if_silent=not started_silent,
                clear_stopping=True,
                startup_reopen_count=startup_reopen_count,
            )

        task = _QueuedUtterance(
            seq_id=cur_seq,
            raw_wav=raw_wav,
            audio_source=src_used,
            origin_win=win_snap,
            no_paste=eff_no_paste,
            silent_hud=eff_silent,
            recorder_lost=stop_rec_lost,
            recovery_count=rec_cnt,
            recovery_gap_ms=rec_gap,
            audio_error=snap_audio_err,
            enqueued_ts=self.clock_fn(),
            origin_probe=origin_probe_snap,
            origin_cancel_token=origin_tok_snap,
            origin_shim_instance_id=origin_shim_id_snap,
            rec_start_ms=rec_start_ms,
            startup_first_byte_ms=startup_first_byte_ms,
            startup_deadzone_ms=startup_deadzone_ms,
            startup_nonzero_timeout=startup_nonzero_timeout,
            startup_reopen_count=startup_reopen_count,
        )
        self._prepare_utterance_hooks(task)
        with self._commit_cv:
            self._capture_phase = "idle"
            self._stopping_capture = False
            self._stopping_silent_hud = False
            if self._stop_evt.is_set():
                stop_out_state = self._recompute_state_locked()
                stopping_abort = True
            else:
                stopping_abort = False
                self._enqueue_utterance_locked(task)
                out_state = self._recompute_state_locked()
        if stopping_abort:
            # Fire origin-probe abort callbacks strictly outside _commit_cv so _commit_cv
            # never wraps subprocess pg_lock / os.killpg work.
            if origin_tok_snap is not None:
                origin_tok_snap.cancel("shutdown")
            self._detach_task_hooks(task)
            return {"ok": False, "ignored": "stopping", "state": stop_out_state, "seq_id": cur_seq}
        self._deferred_paste.wake()
        return {"ok": True, "state": out_state, "seq_id": cur_seq}

    def _enqueue_cancel_cmd(
        self,
        *,
        seq_id: int | None = None,
        silent_hud: bool = False,
        only_inflight: bool = False,
        yield_window: ForegroundWindow | None = None,
        from_hold_cancel: bool = False,
        wait: bool = True,
    ) -> dict[str, Any]:
        arrival_ts = self.clock_fn()
        payload: dict[str, Any] = {
            "seq_id": seq_id,
            "silent_hud": silent_hud,
            "only_inflight": only_inflight,
            "yield_window": yield_window,
            "from_hold_cancel": from_hold_cancel,
            "arrival_ts": arrival_ts,
        }
        # Atomic single-lock startup fast cancel OR FIFO enqueue under self._capture_cv.
        ok, hit, waiter, resp, err = self._enqueue_or_fast_cancel_startup(
            kind="cancel",
            payload=payload,
            wait=wait,
            seq_id=seq_id,
            silent_hud=silent_hud,
            only_inflight=only_inflight,
            arrival_ts=arrival_ts,
        )
        if hit:
            if wait and waiter is not None and waiter.done_evt is not None:
                waiter.done_evt.wait()
                return (
                    waiter.result
                    if waiter.result is not None
                    else {"ok": False, "ignored": "stopping", "state": self.state, "seq_id": self.seq_id}
                )
            return {"ok": True, "queued": True}
        if not ok:
            return resp if resp is not None else {"ok": False, "error": err or "daemon stopping"}
        return resp if resp is not None else {"ok": True, "queued": True}

    def handle_cancel(
        self,
        *,
        seq_id: int | None = None,
        silent_hud: bool = False,
        only_inflight: bool = False,
        yield_window: ForegroundWindow | None = None,
        from_hold_cancel: bool = False,
    ) -> dict[str, Any]:
        return self._enqueue_cancel_cmd(
            seq_id=seq_id,
            silent_hud=silent_hud,
            only_inflight=only_inflight,
            yield_window=yield_window,
            from_hold_cancel=from_hold_cancel,
            wait=True,
        )

    def _exec_cancel_on_lane(
        self,
        *,
        seq_id: int | None = None,
        silent_hud: bool = False,
        only_inflight: bool = False,
        yield_window: ForegroundWindow | None = None,
        from_hold_cancel: bool = False,
        arrival_ts: float | None = None,
    ) -> dict[str, Any]:
        eff_arrival = self.clock_fn() if arrival_ts is None else arrival_ts
        cancel_rec_mode = False
        cancelled_rec_seq = -1
        started_rec_silent = False
        eff_rec_silent = bool(silent_hud)
        origin_tok_snap: CancelToken | None = None
        resume_state = "idle"
        cur_seq_now = 0
        cancelled_tasks: list[_QueuedUtterance] = []
        committed_ids: list[int] = []
        cancel_events: list[threading.Event] = []
        cancel_hooks: list[Callable[[], None]] = []
        immediate_finalize: list[_QueuedUtterance] = []
        wait_finalize_tasks: list[_QueuedUtterance] = []
        pre_cancel_last_seq = 0
        show_idle_tap_hint = False
        idle_resp: dict[str, Any] | None = None
        dp_logs: list[tuple[int, str]] = []
        with self._hud_lock:
            with self._commit_cv:
                if self._stop_evt.is_set():
                    return {"ok": False, "ignored": "stopping", "state": self.state, "seq_id": self.seq_id}
                if (
                    not self._recording_active
                    and yield_window is not None
                    and (yield_window.process or yield_window.bundle_id)
                    and (yield_reason := self._should_yield_hotkey(yield_window)) is not None
                ):
                    return {
                        "ok": False,
                        "ignored": yield_reason,
                        "cancelled_ids": [],
                        "committed_ids": [],
                        "state": self.state,
                        "seq_id": self.seq_id,
                    }
                if only_inflight and (
                    self._recording_active
                    or self._stopping_capture
                    or self._inflight_or_queued_count_locked() == 0
                ):
                    return {
                        "ok": False,
                        "ignored": "not_inflight",
                        "cancelled_ids": [],
                        "committed_ids": [],
                        "state": self.state,
                        "seq_id": self.seq_id,
                    }
                if self._recording_active and (
                    seq_id is None or seq_id == self._recording_seq_id
                ):
                    cancel_rec_mode = True
                    (
                        cancelled_rec_seq,
                        _,
                        started_rec_silent,
                        eff_rec_silent,
                        origin_tok_snap,
                        resume_state,
                    ) = self._cancel_active_recording_locked(
                        eff_arrival=eff_arrival,
                        silent_hud=silent_hud,
                    )
                else:
                    candidates = [
                        t
                        for t, _ in self._iter_pipeline_tasks_locked()
                        if not t.cancel_token.is_cancelled()
                        and (seq_id is None or t.seq_id == seq_id)
                    ]
                    if not candidates:
                        idle_resp, show_idle_tap_hint = self._handle_idle_cancel_locked(
                            seq_id=seq_id,
                            silent_hud=silent_hud,
                            yield_window=yield_window,
                            from_hold_cancel=from_hold_cancel,
                            dp_logs=dp_logs,
                        )
                    else:
                        if seq_id is not None:
                            self._deferred_paste.cancel_matching(seq_id, reason="cancel", disarmed_out=dp_logs)
                        pre_cancel_last_seq = self._last_visible_result_seq
                        for t in candidates:
                            did_cancel, evs, hks = t.cancel_token.mark_cancelled("cancelled")
                            if did_cancel:
                                cancelled_tasks.append(t)
                                cancel_events.extend(evs)
                                cancel_hooks.extend(hks)
                                if t.origin_cancel_token is not None:
                                    _, o_evs, o_hks = t.origin_cancel_token.mark_cancelled("cancelled")
                                    cancel_events.extend(o_evs)
                                    cancel_hooks.extend(o_hks)
                            elif t.cancel_token.is_committed():
                                committed_ids.append(t.seq_id)
                        for t in cancelled_tasks:
                            if not t.claimed:
                                t.claimed = True
                                t.commit_done = True
                                self._pipeline_tasks.remove(t)
                                immediate_finalize.append(t)
                            elif t.stage == "refining":
                                t.commit_done = True
                                self._pipeline_tasks.remove(t)
                                immediate_finalize.append(t)
                            else:
                                wait_finalize_tasks.append(t)
                        resume_state = self._recompute_state_locked()
                        cur_seq_now = self.seq_id
                        if cancelled_tasks:
                            self._commit_cv.notify_all()
            # Dismiss pre-existing failure alerts at cancel-acceptance time (still under _hud_lock,
            # strictly before releasing _hud_lock or waiting up to 250ms for task teardown) so a
            # newly published terminal failure from a concurrently committed utterance is preserved.
            if (
                seq_id is None
                and idle_resp is None
                and not cancel_rec_mode
                and cancelled_tasks
            ):
                self._dismiss_active_alerts_on_unscoped_pipeline_cancel_unlocked()

        self._deferred_paste.emit_disarmed_logs(dp_logs)
        if idle_resp is not None:
            dismissed_toast = (
                self._dismiss_center_toast_on_idle_cancel() if seq_id is None else False
            )
            if dismissed_toast:
                if idle_resp.get("ignored") == "idle":
                    idle_resp = {
                        "ok": True,
                        "dismissed_toast": True,
                        "cancelled_ids": [],
                        "committed_ids": [],
                        "state": idle_resp["state"],
                        "seq_id": idle_resp["seq_id"],
                    }
                else:
                    idle_resp = {**idle_resp, "dismissed_toast": True}
            elif show_idle_tap_hint:
                emit_hint = False
                with self._lock:
                    now_hc = self.clock_fn()
                    if (
                        self.state == "idle"
                        and self._idle_hold_hint_count < self._IDLE_HOLD_HINT_MAX_COUNT
                        and (now_hc - self._last_idle_hold_hint_ts)
                        >= self._IDLE_HOLD_HINT_COOLDOWN_SEC
                    ):
                        self._idle_hold_hint_count += 1
                        self._last_idle_hold_hint_ts = now_hc
                        emit_hint = True
                if emit_hint:
                    hint_txt = format_tap_mode_hint_hud_text(
                        _resolve_effective_ui_language(
                            self.cfg, env=self.env, platform=self.platform
                        )
                    )
                    self._hud("empty", text=hint_txt, duration_ms=3600, clear_main=False)
            return idle_resp

        if cancel_rec_mode:
            resume_state = self._teardown_cancelled_recording_on_lane(
                cancelled_rec_seq=cancelled_rec_seq,
                origin_tok=origin_tok_snap,
                eff_silent=eff_rec_silent,
                started_silent=started_rec_silent,
                resume_state=resume_state,
                show_cancelled_toast=True,
            )
            return {
                "ok": True,
                "cancelled_recording": cancelled_rec_seq,
                "cancelled_ids": [cancelled_rec_seq],
                "committed_ids": [],
                "state": resume_state,
                "seq_id": self.seq_id,
            }

        return self._finish_pipeline_cancel_on_lane(
            cancelled_tasks=cancelled_tasks,
            committed_ids=committed_ids,
            cancel_events=cancel_events,
            cancel_hooks=cancel_hooks,
            immediate_finalize=immediate_finalize,
            wait_finalize_tasks=wait_finalize_tasks,
            pre_cancel_last_seq=pre_cancel_last_seq,
            silent_hud=silent_hud,
            resume_state=resume_state,
            cur_seq_now=cur_seq_now,
        )

    def _handle_idle_cancel_locked(
        self,
        *,
        seq_id: int | None,
        silent_hud: bool,
        yield_window: ForegroundWindow | None,
        from_hold_cancel: bool,
        dp_logs: list[tuple[int, str]] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if seq_id is None:
            had_armed = self._deferred_paste.invalidate_through(
                self.seq_id, reason="cancel", disarmed_out=dp_logs
            )
        else:
            had_armed = self._deferred_paste.cancel_matching(
                seq_id, reason="cancel", disarmed_out=dp_logs
            )
        if had_armed:
            return (
                {
                    "ok": True,
                    "cancelled_deferred": True,
                    "cancelled_ids": [],
                    "committed_ids": [],
                    "state": self.state,
                    "seq_id": self.seq_id,
                },
                False,
            )
        show_idle_tap_hint = False
        cand_hc_win = yield_window if yield_window is not None else ForegroundWindow()
        if (
            from_hold_cancel
            and seq_id is None
            and not silent_hud
            and self.state == "idle"
            and (self.cfg.hotkey.trigger_mode or "tap_toggle").strip().lower()
            == "tap_toggle"
            and self._start_gate_reason(cand_hc_win) is None
        ):
            show_idle_tap_hint = True
        return (
            {
                "ok": seq_id is None,
                "ignored": "not_found" if seq_id is not None else "idle",
                "cancelled_ids": [],
                "committed_ids": [],
                "state": self.state,
                "seq_id": self.seq_id,
            },
            show_idle_tap_hint,
        )

    def _finish_pipeline_cancel_on_lane(
        self,
        *,
        cancelled_tasks: list[_QueuedUtterance],
        committed_ids: list[int],
        cancel_events: list[threading.Event],
        cancel_hooks: list[Callable[[], None]],
        immediate_finalize: list[_QueuedUtterance],
        wait_finalize_tasks: list[_QueuedUtterance],
        pre_cancel_last_seq: int,
        silent_hud: bool,
        resume_state: str,
        cur_seq_now: int,
    ) -> dict[str, Any]:
        CancelToken.fire_cancel_callbacks(cancel_events, cancel_hooks)
        cancelled_ids = [t.seq_id for t in cancelled_tasks]
        if not cancelled_ids:
            return {
                "ok": False,
                "ignored": (
                    "stopping"
                    if not committed_ids and self._stop_evt.is_set()
                    else "already_committed"
                ),
                "cancelled_ids": [],
                "committed_ids": committed_ids,
                "state": resume_state,
                "seq_id": cur_seq_now,
            }

        for cid in cancelled_ids:
            self._cancel_remote_prefetch(seq_id=cid)
        any_visible_cancelled = any(not t.silent_hud for t in cancelled_tasks)

        for t in immediate_finalize:
            if not self._finalize_cancelled_utterance(t):
                wait_finalize_tasks.append(t)
            self._detach_task_hooks(t)

        with self._commit_cv:
            pending_finalize = [t for t in wait_finalize_tasks if not t.finalize_done]
            if pending_finalize:
                # 2.0s absorbs Windows icacls private-ACL failed/ stash & loaded disk I/O
                # (wakes immediately on notify_all(); well within FAST_IPC_TIMEOUTS["cancel"] = 8.0s).
                self._commit_cv.wait_for(
                    lambda: self._stop_evt.is_set()
                    or all(t.finalize_done for t in pending_finalize),
                    timeout=2.0,
                )
            resume_state = self._recompute_state_locked()
            cur_seq_now = self.seq_id

        if any_visible_cancelled:
            self._sync_hud(
                event_state=("cancelled" if not silent_hud else ""),
                event_silent=False,
                max_event_seq=max(max(cancelled_ids), pre_cancel_last_seq),
            )

        return {
            "ok": True,
            "cancelled_ids": cancelled_ids,
            "committed_ids": committed_ids,
            "state": resume_state,
            "seq_id": cur_seq_now,
        }

    def _wait_clipboard_settle(
        self,
        cancel_token: CancelToken | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        deadline: float | None = None,
    ) -> bool:
        with self._lock:
            busy_until = self._clipboard_busy_until
        rem = busy_until - self.clock_fn()
        if rem > 0.0:
            wait_sec = rem
            if deadline is not None and self.sleep_fn is time.sleep:
                rem_dl = deadline - time.monotonic()
                if rem_dl <= 0.0:
                    return False
                wait_sec = min(wait_sec, rem_dl)
            _sleep_cooperative(
                wait_sec,
                sleep_fn=self.sleep_fn,
                is_cancelled=lambda: self._stop_evt.is_set()
                or (cancel_token is not None and cancel_token.is_cancelled())
                or (is_cancelled is not None and is_cancelled()),
                cancel_token=cancel_token,
            )
            return True
        return False

    def _mark_clipboard_busy_locked(self) -> None:
        now_done = self.clock_fn()
        with self._lock:
            self._clipboard_busy_until = max(self._clipboard_busy_until, now_done + self._paste_settle_sec)

    def _note_clipboard_paste(self, paste_out: PasteOutcome) -> None:
        if paste_out.used_clipboard_paste:
            self._mark_clipboard_busy_locked()

    def _on_deferred_pasted_locked(self, used_clipboard_paste: bool = False) -> None:
        if used_clipboard_paste:
            self._mark_clipboard_busy_locked()

    def _on_deferred_pasted_after(self, seq_id: int, origin_win: ForegroundWindow) -> None:
        del seq_id, origin_win
        txt = format_deferred_pasted_hud_text(
            _resolve_effective_ui_language(self.cfg, env=self.env, platform=self.platform)
        )
        with self._hud_lock:
            with self._lock:
                if self._stop_evt.is_set() or self._recording_active or self._stopping_capture:
                    return
                main_visible = self._last_main_hud.visible
                if not main_visible:
                    self._last_main_hud = MainHudState()
            if main_visible:
                calls: list[HudCall] = [("done", txt, 1000, "toast", False, None, 0)]
            else:
                calls = [("done", txt, 1000, None, None, True, 0)]
            self._emit_hud_calls_unlocked(calls)

    def _deliver_for_utterance(
        self,
        task: _QueuedUtterance,
        final_text: str,
        origin_win: ForegroundWindow,
        *,
        same_window_verifier: Callable[[ForegroundWindow], bool] | None = None,
    ) -> PasteOutcome:
        with self._deliver_lock:
            if self._stop_evt.is_set() or task.cancel_token.is_cancelled():
                return PasteOutcome(False, False, "cancelled", "")
            can_defer = (
                self.cfg.delivery.deferred_paste_timeout_sec > 0
                and not task.no_paste and task.audio_source not in ("retry", "file", "selftest_wav")
            )
            desktop_anchor = extract_desktop_session_anchor(same_window_verifier) if can_defer else None
            target_key = (
                self._deferred_paste.resolve_target_key(
                    origin_win, desktop_session_anchor=desktop_anchor
                )
                if can_defer
                else None
            )
            same_slot_queued = (target_key is not None) and self._deferred_paste.has_live_items(
                target_key, origin_win=origin_win
            )
            extra_deliv_kw: dict[str, Any] = {}
            if same_window_verifier is not None:
                extra_deliv_kw["same_window_verifier"] = same_window_verifier
            if same_slot_queued:
                extra_deliv_kw["clipboard_only"] = True
            if getattr(self.platform.deliver_text, "_accepts_cancel_token", False) is True:
                extra_deliv_kw["cancel_token"] = task.cancel_token

            def _before_commit() -> bool:
                if task.cancel_token.is_committed():
                    return True
                return (not self._stop_evt.is_set()) and task.cancel_token.try_commit()

            paste_out = self.platform.deliver_text(
                final_text, seq_id=task.seq_id, target_hwnd=origin_win.hwnd, origin_window=origin_win,
                suppress_beep=lambda: self._is_recording_or_stopping() or task.silent_hud,
                is_cancelled=lambda: (not task.cancel_token.is_committed() and self._stop_evt.is_set()) or task.cancel_token.is_cancelled(),
                before_clipboard_write=lambda: self._wait_clipboard_settle(task.cancel_token),
                before_commit=_before_commit, **extra_deliv_kw,
            )
            if paste_out.used_clipboard_paste:
                self._mark_clipboard_busy_locked()
            if paste_out.consumed_fallback_ids:
                self._deferred_paste.note_consumed_fallback_ids(
                    paste_out.consumed_fallback_ids, shim_instance_id=paste_out.shim_instance_id
                )
            if (
                can_defer and not paste_out.pasted and paste_out.clipboard and paste_out.shim_instance_id > 0
                and (paste_out.reason == "focus_changed" or (same_slot_queued and paste_out.reason == "clipboard_only"))
            ):
                task.deferred_armed = self._deferred_paste.enqueue(
                    origin_win=origin_win, text=final_text, seq_id=task.seq_id,
                    fallback_id=paste_out.clipboard_seq, shim_instance_id=paste_out.shim_instance_id,
                    origin_shim_instance_id=task.origin_shim_instance_id,
                    timeout_sec=self.cfg.delivery.deferred_paste_timeout_sec,
                    force_same_slot=same_slot_queued, consumed_fallback_ids=paste_out.consumed_fallback_ids,
                    desktop_session_anchor=desktop_anchor,
                    same_window_verifier=same_window_verifier,
                )
            return paste_out

    def _deliver_for_selftest(
        self,
        text: str,
        *,
        seq_id: int,
        target_hwnd: int = 0,
        origin_window: ForegroundWindow | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        before_commit: Callable[[], bool] | None = None,
        same_window_verifier: Callable[[ForegroundWindow], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> PasteOutcome:
        with self._deliver_lock:
            def _aborted() -> bool:
                return bool(
                    self._stop_evt.is_set()
                    or (cancel_token is not None and cancel_token.is_cancelled())
                    or (is_cancelled is not None and is_cancelled())
                )

            if _aborted():
                return PasteOutcome(False, False, "cancelled", "")

            def _guarded_before_commit() -> bool:
                if _aborted():
                    return False
                if before_commit is not None:
                    return bool(before_commit())
                return True

            selftest_deliv_kw: dict[str, Any] = {}
            if (
                cancel_token is not None
                and getattr(self.platform.deliver_text, "_accepts_cancel_token", False) is True
            ):
                selftest_deliv_kw["cancel_token"] = cancel_token
            paste_out = self.platform.deliver_text(
                text,
                seq_id=seq_id,
                target_hwnd=target_hwnd,
                origin_window=origin_window,
                suppress_beep=True,
                is_cancelled=_aborted,
                before_clipboard_write=lambda: self._wait_clipboard_settle(cancel_token),
                before_commit=_guarded_before_commit,
                same_window_verifier=same_window_verifier,
                **selftest_deliv_kw,
            )
            self._note_clipboard_paste(paste_out)
            return paste_out

    def _stash_task_wav_once(
        self,
        task: _QueuedUtterance,
        *,
        gate: AudioGateResult | None,
        snap: SessionSnapshot | None,
        win: ForegroundWindow,
        workspace_cwd: str = "",
        allow_during_shutdown: bool = False,
    ) -> str:
        with task.stash_lock:
            if task.stashed_done:
                return task.saved_audio
            if self._stop_evt.is_set() and not allow_during_shutdown:
                return ""
            task.stashed_done = True
            if (
                task.cancel_token.reason == "shutdown"
                or task.audio_source in ("file", "selftest_wav")
            ):
                return ""
            if task.audio_source == "retry":
                task.saved_audio = _existing_recoverable_retry_audio(task.saved_audio, self.runtime_dir)
                return task.saved_audio
            eff_gate = gate
            if eff_gate is None and len(task.raw_wav) > 44:
                try:
                    eff_gate = process_wav(
                        task.raw_wav,
                        self.cfg.audio,
                        reject_steady_noise=(
                            task.audio_source not in ("retry", "file", "selftest_wav")
                            and not task.recorder_lost
                        ),
                    )
                except Exception:
                    eff_gate = None
            if eff_gate is None or not eff_gate.passed or not eff_gate.wav_bytes:
                return ""
            saved = save_failed_audio(
                eff_gate.wav_bytes,
                self.runtime_dir,
                duration_sec=eff_gate.duration_sec,
                label=_derive_failed_label(snap, win, workspace_cwd),
            )
            task.saved_audio = str(saved) if saved is not None else ""
            return task.saved_audio

    def _can_commit_locked(self, task: _QueuedUtterance) -> bool:
        if self._stop_evt.is_set() or task.cancel_token.is_cancelled():
            return True
        for prev in self._pipeline_tasks:
            if prev is task:
                return True
            if prev.cancel_token.is_cancelled():
                continue
            if not prev.commit_done:
                return False
        return True

    def _pipeline_worker_loop(self, worker_idx: int) -> None:
        _ = worker_idx
        while True:
            task: _QueuedUtterance | None = None
            with self._commit_cv:
                while not self._stop_evt.is_set():
                    for cand in self._pipeline_tasks:
                        if not cand.claimed:
                            cand.claimed = True
                            task = cand
                            break
                    if task is not None:
                        break
                    self._commit_cv.wait()
                if self._stop_evt.is_set():
                    self._recompute_state_locked()
                    self._commit_cv.notify_all()
                    return
                self._active_workers += 1
                self._recompute_state_locked()
            assert task is not None
            try:
                self.run_utterance(task)
            finally:
                with self._commit_cv:
                    self._active_workers = max(0, self._active_workers - 1)
                    self._recompute_state_locked()
                    self._commit_cv.notify_all()

    def _finalize_cancelled_utterance(
        self,
        task: _QueuedUtterance,
        *,
        st: _Stage1State | None = None,
        sync_hud_after: bool = False,
    ) -> bool:
        with self._commit_cv:
            if task.outcome_claimed:
                return False
            task.outcome_claimed = True
            task.commit_done = True
            if task in self._pipeline_tasks:
                self._pipeline_tasks.remove(task)
            eff_st = st if st is not None else task.st
            self._recompute_state_locked()
            self._commit_cv.notify_all()
        try:
            cancel_reason = task.cancel_token.reason
            if cancel_reason == "shutdown" or (
                cancel_reason != "cancelled" and self._stop_evt.is_set()
            ):
                return False
            if eff_st is None:
                now_ts = time.time()
                eff_st = _Stage1State(
                    t_total0=time.monotonic(),
                    queue_wait_ms=max(0, int(round((self.clock_fn() - task.enqueued_ts) * 1000))),
                    win=task.origin_win,
                    utterance_id=generate_utterance_id(now_ts),
                    record_ts=now_ts,
                    record_ts_iso=format_local_iso_ts(now_ts),
                )
            saved_p = self._stash_task_wav_once(
                task,
                gate=eff_st.gate,
                snap=eff_st.snap,
                win=eff_st.win,
                workspace_cwd=eff_st.workspace_cwd,
                allow_during_shutdown=(cancel_reason == "cancelled"),
            )
            res_c = _make_pipeline_result(
                task.seq_id,
                task.audio_source,
                eff_st,
                skipped_reason="cancelled",
                refined=eff_st.ref_res,
                saved_audio=saved_p,
            )
            summary = self._build_summary(
                task.seq_id,
                res_c,
                dry_run=task.no_paste,
                recorder_lost=task.recorder_lost,
                recovery_count=task.recovery_count,
                recovery_gap_ms=task.recovery_gap_ms,
                audio_error=task.audio_error,
                rec_start_ms=task.rec_start_ms,
                startup_first_byte_ms=task.startup_first_byte_ms,
                startup_deadzone_ms=task.startup_deadzone_ms,
                startup_nonzero_timeout=task.startup_nonzero_timeout,
                startup_reopen_count=task.startup_reopen_count,
            )
            summary.setdefault("id", generate_utterance_id())
            summary.setdefault("ts", format_local_iso_ts())
            self._append_diag(summary)
            with self._commit_cv:
                self._record_result_locked(summary, allow_older_seq=False)
                task.finalize_done = True
                self._recompute_state_locked()
                self._commit_cv.notify_all()
        finally:
            if not task.finalize_done:
                with self._commit_cv:
                    task.finalize_done = True
                    self._commit_cv.notify_all()
        if sync_hud_after and not self._stop_evt.is_set():
            self._sync_hud()
        return True

    def _format_commit_hud_text(
        self,
        st: _Stage1State,
        summary: Mapping[str, Any],
        hud_st: str,
        *,
        deferred_armed: bool = False,
    ) -> str:
        if hud_st == "copied":
            if deferred_armed:
                return format_copied_hud_text(
                    "deferred_armed",
                    _resolve_effective_ui_language(
                        self.cfg, env=self.env, platform=self.platform
                    ),
                )
            paste_reason = str(summary.get("paste_reason") or "")
            low_pr = paste_reason.strip().lower()
            if any(
                tok in low_pr
                for tok in (
                    "session_conflict",
                    "accessibility_denied",
                    "automation_denied",
                    "hotkey_held",
                    "key_held",
                    "manual_paste",
                    "focus_unknown",
                    "send_input_failed",
                    "send_input_partial",
                )
            ):
                return format_copied_hud_text(
                    paste_reason,
                    _resolve_effective_ui_language(
                        self.cfg, env=self.env, platform=self.platform
                    ),
                )
            if self.cfg.delivery.deferred_paste_timeout_sec > 0 and low_pr == "focus_changed":
                return format_copied_hud_text(
                    "deferred_unarmed",
                    _resolve_effective_ui_language(
                        self.cfg, env=self.env, platform=self.platform
                    ),
                )
        elif hud_st == "empty" and str(summary.get("skipped_reason") or "").strip().lower() == "too_short":
            return format_too_short_hud_text(
                _resolve_effective_ui_language(
                    self.cfg, env=self.env, platform=self.platform
                )
            )
        elif hud_st == "refiner_fallback":
            return format_refiner_fallback_hud_text(
                str(summary.get("refiner_warning") or ""),
                copied_only=bool(not summary.get("pasted") and summary.get("clipboard")),
                lang=_resolve_effective_ui_language(
                    self.cfg, env=self.env, platform=self.platform
                ),
            )
        elif hud_st in ("error", "error_retry"):
            err_str = str(summary.get("error") or "")
            lang_eff = _resolve_effective_ui_language(
                self.cfg, env=self.env, platform=self.platform
            )
            saved_retry = hud_st == "error_retry"
            if (
                st.asr_res is None
                and (
                    self._codex_audio_paused_by_oauth
                    or (
                        _classify_upstream_error(err_str) in ("auth", "billing", "quota")
                        and self._has_config_drifted()
                    )
                )
            ):
                return format_config_drift_hud_text(
                    saved_for_retry=saved_retry,
                    lang=lang_eff,
                )
            return format_asr_error_hud_text(
                err_str,
                saved_for_retry=saved_retry,
                lang=lang_eff,
            )
        return ""

    def _log_terminal_failure_outcome(
        self,
        seq_id: int,
        hud_st: str,
        summary: Mapping[str, Any],
    ) -> None:
        try:
            st_low = (hud_st or "").strip().lower()
            if st_low not in TERMINAL_FAILURE_HUD_STATES:
                return
            raw_err = str(summary.get("error") or "").strip()
            delivery_st = str(summary.get("delivery_status") or "").strip().lower()
            if st_low.startswith("partial_asr"):
                category = "partial_asr"
            elif st_low in ("asr_empty", "asr_empty_retry"):
                category = "empty_asr"
            elif st_low in ("paste_failed", "paste_failed_retry"):
                category = "paste_failed"
            elif raw_err:
                category = _classify_upstream_error(raw_err)
            else:
                category = "unknown"
            http_code = extract_http_status_code(raw_err) if raw_err else None
            http_label = str(http_code) if http_code is not None else "none"
            raw_saved = str(summary.get("saved_audio") or "").strip()
            saved_label = Path(raw_saved).name if raw_saved else "none"
            parts = [
                f"utterance failure seq_id={int(seq_id)}",
                f"hud_state={st_low}",
                f"category={category}",
                f"http={http_label}",
                f"saved_audio={saved_label}",
            ]
            if st_low.startswith("partial_asr") and delivery_st in ("pasted", "copied"):
                parts.append(f"delivery={delivery_st}")
            missed = int(summary.get("asr_missed_chunks") or 0)
            if missed > 0:
                parts.append(f"missed_chunks={missed}")
            self._log_info(" ".join(parts))
        except Exception:
            pass

    def _publish_utterance_outcome(
        self,
        task: _QueuedUtterance,
        st: _Stage1State,
        outcome: tuple[dict[str, Any], str, int, str],
    ) -> None:
        summary, hud_st, hud_dur_ms, beep_k = outcome
        if task.deferred_armed is True:
            summary["deferred_armed"] = True
        summary.setdefault("id", generate_utterance_id())
        summary.setdefault("ts", format_local_iso_ts())
        self._append_diag(summary)
        self._log_terminal_failure_outcome(task.seq_id, hud_st, summary)
        if self._stop_evt.is_set():
            with self._commit_cv:
                task.outcome_claimed = True
                task.commit_done = True
                task.finalize_done = True
                if task in self._pipeline_tasks:
                    self._pipeline_tasks.remove(task)
                self._record_result_locked(summary)
                self._recompute_state_locked()
                self._commit_cv.notify_all()
            return
        copied_hud_text = self._format_commit_hud_text(
            st, summary, hud_st, deferred_armed=task.deferred_armed
        )
        play_beep = ""
        with self._hud_lock:
            hud_calls: list[HudCall] = []
            apply_res = st.inline_hotwords_apply
            emit_inline_toast = False
            with self._commit_cv:
                task.outcome_claimed = True
                task.commit_done = True
                task.finalize_done = True
                if task in self._pipeline_tasks:
                    self._pipeline_tasks.remove(task)
                rec_active = self._recording_active or self._stopping_capture
                self._record_result_locked(summary)
                if not self._stop_evt.is_set():
                    desired = self._derive_main_hud_locked()
                    eff_hud_text = copied_hud_text
                    eff_hud_dur_ms = hud_dur_ms
                    raw_dur_sec = (
                        float(st.gate.duration_sec)
                        if st.gate is not None
                        else float(summary.get("raw_audio_sec") or 0.0)
                    )
                    center_protected = self._is_center_toast_protected_unlocked(self.clock_fn())
                    pre_inline_toast = (
                        not task.silent_hud
                        and _should_emit_inline_hotwords_toast(
                            apply_res,
                            hud_st=hud_st,
                            asr_missed_chunks=st.asr_missed_chunks,
                            delivery_owns_toast=False,
                        )
                    )
                    if (
                        not self._long_dictation_copy_last_hint_shown
                        and not task.silent_hud
                        and not rec_active
                        and not desired.visible
                        and not center_protected
                        and not pre_inline_toast
                        and getattr(self.platform, "hud", None) is not None
                        and hud_st == "done"
                        and st.used_clipboard_paste
                        and st.recent_delivery_recoverable
                        and raw_dur_sec >= LONG_DICTATION_COPY_LAST_HINT_MIN_SEC
                    ):
                        eff_hud_text = format_done_copy_last_hint_hud_text(
                            _resolve_effective_ui_language(
                                self.cfg, env=self.env, platform=self.platform
                            )
                        )
                        eff_hud_dur_ms = LONG_DICTATION_COPY_LAST_HINT_DURATION_MS
                        self._long_dictation_copy_last_hint_shown = True
                    hud_calls, self._last_main_hud = plan_main_hud_transition(
                        self._last_main_hud,
                        desired,
                        rec_active=rec_active,
                        event_state=hud_st,
                        event_text=eff_hud_text,
                        event_duration_ms=eff_hud_dur_ms,
                        event_silent=task.silent_hud,
                    )
                    delivery_owns_toast = hud_st == "copied" and any(
                        c[0] == "copied" and c[3] == "toast" for c in hud_calls
                    )
                    emit_inline_toast = (
                        not task.silent_hud
                        and _should_emit_inline_hotwords_toast(
                            apply_res,
                            hud_st=hud_st,
                            asr_missed_chunks=st.asr_missed_chunks,
                            delivery_owns_toast=delivery_owns_toast,
                        )
                    )
                    if not task.silent_hud and (hud_st or emit_inline_toast):
                        self._last_visible_result_seq = max(
                            self._last_visible_result_seq, int(task.seq_id)
                        )
                    play_beep = "" if (task.silent_hud or rec_active) else beep_k
                # Publish last_result and _last_main_hud before flipping self.state to idle.
                self._recompute_state_locked()
                self._commit_cv.notify_all()
            self._emit_hud_calls_unlocked(hud_calls)
            if emit_inline_toast and apply_res is not None:
                self._emit_hud_calls_unlocked(
                    [
                        (
                            _inline_hotwords_toast_hud_state(apply_res),
                            apply_res.toast_text,
                            6000,
                            "toast",
                            False,
                            None,
                            0,
                        )
                    ],
                    non_preempting=True,
                )
        if play_beep:
            self.platform.beep(play_beep)
        apply_res = st.inline_hotwords_apply
        if apply_res is not None and "lock_busy" in apply_res.skipped_reasons:
            self._log_info("inline hotwords edit skipped: lock busy")

    def run_utterance(self, task: _QueuedUtterance) -> None:
        """Execute one utterance end-to-end on a single linear pipeline worker thread."""
        q_wait_ms = max(0, int(round((self.clock_fn() - task.enqueued_ts) * 1000)))
        now_ts = time.time()
        st = _Stage1State(
            t_total0=time.monotonic(),
            queue_wait_ms=q_wait_ms,
            win=task.origin_win,
            utterance_id=generate_utterance_id(now_ts),
            record_ts=now_ts,
            record_ts_iso=format_local_iso_ts(now_ts),
        )
        cancel_fn = lambda: self._stop_evt.is_set() or task.cancel_token.is_cancelled()
        reason_fn = lambda: (
            (task.cancel_token.reason or "cancelled")
            if task.cancel_token.is_cancelled()
            else ("shutdown" if self._stop_evt.is_set() else "")
        )
        with self._lock:
            task.st = st
        stage2_ref_res: RefinerResult | None = None
        run_exc: Exception | None = None
        utt_refiner: BaseRefiner = self.refiner
        utt_history: GeneralHistoryStore | None = None
        utt_recent: RecentUtteranceBuffer | None = None
        utt_oauth_profile = ""
        utt_oauth_sub = ""
        utt_hist_gen = 0
        pinned_utt_refiner = False
        try:
            try:
                self._maybe_hot_reload_oauth_refiner()
            except Exception as reload_exc:
                self._log_info(f"oauth hot-reload skipped: {self._redact(reload_exc)}")
            (
                acquired_ref,
                utt_history,
                utt_recent,
                utt_oauth_profile,
                utt_oauth_sub,
                utt_hist_gen,
            ) = self._acquire_pinned_utterance_context()
            if acquired_ref is not None:
                utt_refiner = acquired_ref
                pinned_utt_refiner = True
            else:
                utt_refiner = self.refiner
                pinned_utt_refiner = False
            if not task.silent_hud and not cancel_fn():
                self._sync_hud()
            _raise_if_cancelled(
                task.cancel_token, cancel_check=cancel_fn, cancel_reason_fn=reason_fn
            )

            # 1. Audio gate (lock-free, CPU-only)
            try:
                gate_ok = _execute_audio_gate(
                    st,
                    task.raw_wav,
                    cfg=self.cfg,
                    platform=self.platform,
                    audio_source=task.audio_source,
                    cancel_token=task.cancel_token,
                    cancel_check=cancel_fn,
                    cancel_reason_fn=reason_fn,
                    recorder_lost=task.recorder_lost,
                )
            except Exception as exc:
                if rsn := reason_fn():
                    raise OperationCancelled(rsn) from None
                run_exc = exc
                gate_ok = False

            # 2. Stage 1 serialized via self._stage1_active on self._commit_cv (origin -> context -> ASR)
            if gate_ok and run_exc is None and not st.skipped_reason:
                entered_stage1 = False
                with self._commit_cv:
                    while (
                        self._stage1_active
                        and not self._stop_evt.is_set()
                        and not task.cancel_token.is_cancelled()
                        and not self._codex_audio_paused_by_oauth
                    ):
                        self._commit_cv.wait()
                    _raise_if_cancelled(
                        task.cancel_token, cancel_check=cancel_fn, cancel_reason_fn=reason_fn
                    )
                    if self._codex_audio_paused_by_oauth:
                        run_exc = AsrError(
                            _CODEX_AUDIO_OAUTH_PAUSED_REASON,
                            retry_kind="never",
                            request_sent=False,
                        )
                    else:
                        self._stage1_active = True
                        entered_stage1 = True
                if entered_stage1:
                    pinned_asr_stage1 = False
                    try:
                        if self._oauth_hot_reload_enabled and self._is_codex_cli_single_hop_asr():
                            try:
                                self._maybe_hot_reload_oauth_refiner()
                            except Exception as reload_exc:
                                self._log_info(f"oauth hot-reload skipped: {self._redact(reload_exc)}")
                            with self._commit_cv:
                                _raise_if_cancelled(
                                    task.cancel_token,
                                    cancel_check=cancel_fn,
                                    cancel_reason_fn=reason_fn,
                                )
                                paused_now = self._codex_audio_paused_by_oauth
                            if paused_now:
                                run_exc = AsrError(
                                    _CODEX_AUDIO_OAUTH_PAUSED_REASON,
                                    retry_kind="never",
                                    request_sent=False,
                                )
                        if run_exc is None:
                            pinned_asr_stage1 = self._acquire_asr_user()
                            if not pinned_asr_stage1:
                                raise OperationCancelled("shutdown")
                            _execute_stage1(
                                st,
                                task.raw_wav,
                                cfg=self.cfg,
                                env=self.env,
                                tracker=self.tracker,
                                eff_asr=self.asr_provider,
                                eff_refiner=utt_refiner,
                                platform=self.platform,
                                origin_window=task.origin_win,
                                window_title_override=None,
                                audio_source=task.audio_source,
                                explicit_mode="auto",
                                seq_id=task.seq_id,
                                max_chunk_sec=None,
                                is_current_seq=None,
                                is_cancelled=cancel_fn,
                                cancel_token=task.cancel_token,
                                cancel_check=cancel_fn,
                                cancel_reason_fn=reason_fn,
                                archive_sink=self._register_archive_thread,
                                recorder_lost=task.recorder_lost,
                                origin_probe=task.origin_probe,
                                origin_resolve_timeout_sec=self._origin_resolve_timeout_sec,
                                gate_done=True,
                                general_history=utt_history,
                            )
                            task.origin_win = st.win
                    except OperationCancelled:
                        raise
                    except Exception as exc:
                        if rsn := reason_fn():
                            raise OperationCancelled(rsn) from None
                        run_exc = exc
                    finally:
                        if pinned_asr_stage1:
                            self._sync_codex_cli_asr_pipeline_status(self.asr_provider)
                            self._release_asr_user()
                        with self._commit_cv:
                            self._stage1_active = False
                            self._commit_cv.notify_all()

            if st.skipped_reason and task.origin_cancel_token is not None:
                task.origin_cancel_token.cancel(st.skipped_reason)

            # 3. Stage 2 refine (up to N=2 concurrent workers, outside Stage 1 serialization)
            if run_exc is None and not st.skipped_reason:
                assert st.asr_res is not None
                will_refine = _will_run_stage2_refiner(self.cfg, utt_refiner, st.asr_res)
                if will_refine:
                    with self._lock:
                        task.stage = "refining"
                        self._recompute_state_locked()
                    if not task.silent_hud and not cancel_fn():
                        self._sync_hud()
                try:
                    stage2_ref_res = _execute_stage2_refine(
                        st,
                        refiner=utt_refiner,
                        tracker=self.tracker,
                        is_cancelled=cancel_fn,
                        cancel_token=task.cancel_token,
                        cancel_reason_fn=reason_fn,
                        general_history=utt_history,
                        will_run_stage2=will_refine,
                        recent_utterances=(None if task.no_paste else utt_recent),
                        recent_utterances_gen=utt_hist_gen,
                        inline_commands_enabled=bool(self.cfg.hotwords.inline_commands),
                        oauth_pinned_profile=utt_oauth_profile,
                        oauth_expected_account_sub=utt_oauth_sub,
                    )
                except Exception as exc:
                    if rsn := reason_fn():
                        raise OperationCancelled(rsn) from None
                    run_exc = exc
                finally:
                    self._sync_codex_cli_pipeline_status(utt_refiner)

            # 4. Ordered commit gate on self._commit_cv (reusing self._lock)
            with self._commit_cv:
                while not self._can_commit_locked(task):
                    self._commit_cv.wait()

            # 5. Pre-commit cancel check -> try_commit() -> irreversible delivery -> archive -> HUD
            _raise_if_cancelled(
                task.cancel_token, cancel_check=cancel_fn, cancel_reason_fn=reason_fn
            )
            outcome = finalize_commit_slot_outcome(
                task=task,
                st=st,
                slot_exc=run_exc,
                stage2_ref_res=stage2_ref_res,
                stop_evt=self._stop_evt,
                platform=self.platform,
                tracker=self.tracker,
                env=self.env,
                asr_provider=self.asr_provider,
                refiner=utt_refiner,
                redact_fn=self._redact,
                summarize_fn=lambda res: self._build_summary(
                    task.seq_id,
                    res,
                    dry_run=task.no_paste,
                    recorder_lost=task.recorder_lost,
                    recovery_count=task.recovery_count,
                    recovery_gap_ms=task.recovery_gap_ms,
                    audio_error=task.audio_error,
                    rec_start_ms=task.rec_start_ms,
                    startup_first_byte_ms=task.startup_first_byte_ms,
                    startup_deadzone_ms=task.startup_deadzone_ms,
                    startup_nonzero_timeout=task.startup_nonzero_timeout,
                    startup_reopen_count=task.startup_reopen_count,
                ),
                stash_fn=lambda: self._stash_task_wav_once(
                    task, gate=st.gate, snap=st.snap, win=st.win, workspace_cwd=st.workspace_cwd
                ),
                deliver_fn=lambda t, txt, win, ver: self._deliver_for_utterance(
                    t, txt, win, same_window_verifier=ver
                ),
                on_archive_ready=lambda res_ok: _maybe_spawn_utterance_archive(
                    cfg=self.cfg,
                    env=self.env,
                    raw_wav=task.raw_wav,
                    st=st,
                    res=res_ok,
                    audio_source=task.audio_source,
                    archive_sink=self._register_archive_thread,
                    creds=self.creds,
                    stop_evt=self._stop_evt,
                    version=__version__,
                    build_id=self.build_id,
                ),
                general_history=utt_history,
                refiner_provider=self.cfg.refiner.provider,
                redact_text_fn=self._redact_str,
                can_commit_history_fn=lambda: (
                    task.cancel_token.is_committed()
                    and self._is_active_general_history(utt_history, expected_gen=utt_hist_gen)
                ),
                on_history_committed=lambda: self._on_general_history_committed(
                    utt_history, utt_hist_gen
                ),
                recent_utterances=utt_recent,
                inline_commands_enabled=bool(self.cfg.hotwords.inline_commands),
                recent_utterances_gen=utt_hist_gen,
                can_record_recent_fn=lambda: (
                    task.cancel_token.is_committed()
                    and self._is_active_recent_utterances(utt_recent, expected_gen=utt_hist_gen)
                ),
                on_delivery_recorded=lambda res_ok: self._record_recent_delivery(st, res_ok),
                ui_lang=_resolve_effective_ui_language(
                    self.cfg, env=self.env, platform=self.platform
                ),
            )
            if outcome is None:
                if (
                    not task.cancel_token.cancel("shutdown")
                    and task.cancel_token.reason == "cancelled"
                ):
                    raise OperationCancelled("cancelled")
                return
            if outcome[0].get("skipped_reason") == "cancelled":
                raise OperationCancelled("cancelled")
            self._publish_utterance_outcome(task, st, outcome)
        except OperationCancelled as cancel_exc:
            rsn = cancel_exc.reason or reason_fn() or "cancelled"
            if rsn == "shutdown":
                if (
                    not task.cancel_token.cancel("shutdown")
                    and task.cancel_token.reason == "cancelled"
                ):
                    rsn = "cancelled"
            if task.origin_cancel_token is not None:
                task.origin_cancel_token.cancel(rsn)
            if rsn != "shutdown":
                self._finalize_cancelled_utterance(
                    task, st=st, sync_hud_after=not self._stop_evt.is_set()
                )
        finally:
            if pinned_utt_refiner:
                self._release_pinned_refiner(utt_refiner)
            self._detach_task_hooks(task)
            with self._commit_cv:
                task.commit_done = True
                if not task.outcome_claimed:
                    task.finalize_done = True
                if task in self._pipeline_tasks:
                    self._pipeline_tasks.remove(task)
                self._recompute_state_locked()
                self._commit_cv.notify_all()

    def _maybe_prefetch_remote(self, win: ForegroundWindow, *, seq_id: int) -> None:
        if not self.cfg.remote.enabled or win.origin_drifted:
            return
        pref_fn = getattr(self.tracker, "prefetch_remote_session", None)
        if pref_fn is None:
            return
        try:
            should_sync, _ = _resolve_pipeline_window_routing(
                win,
                platform=self.platform,
                origin_window=win,
                window_title_override=None,
                audio_source="live",
                explicit_mode="auto",
                env=self.env,
            )
            if not should_sync:
                return
            inc_git = bool(self.cfg.refiner.include_git_status)

            def _do_prefetch() -> None:
                with self._lock:
                    if self._stop_evt.is_set() or (
                        self._recording_seq_id != seq_id
                        and not self._is_seq_inflight_locked(seq_id)
                        and self._rec_seq_id != seq_id
                    ):
                        return
                pref_kwargs: dict[str, Any] = {
                    "window_tty": win.tty,
                    "window_cwd": win.cwd,
                    "window_pid": win.pid,
                    "window_process": win.process,
                    "bundle_id": win.bundle_id,
                    "document": win.document,
                    "tmux_socket": win.tmux_socket,
                    "tmux_pane": win.tmux_pane,
                    "seq_id": seq_id,
                    "include_git_info": inc_git,
                }
                if win.tty_ambiguous or win.ghostty_window_fallback:
                    pref_kwargs["allow_unscoped_fallback"] = False
                pref_fn(win.title, **pref_kwargs)

            rm = getattr(self.tracker, "remote_manager", None)
            if rm is not None and hasattr(rm, "spawn_async_task"):
                rm.spawn_async_task(_do_prefetch, seq_id=seq_id)
            else:
                _do_prefetch()
        except Exception:
            pass

    def _cancel_remote_prefetch(self, *, seq_id: int | None = None) -> None:
        cancel_fn = getattr(self.tracker, "cancel_remote_prefetch", None)
        if cancel_fn is not None:
            try:
                cancel_fn(seq_id=seq_id)
            except Exception:
                pass

    def _initiate_shutdown(self) -> list[threading.Thread]:
        self._cancel_max_duration_timer()
        self._cancel_startup_hud_timer()
        self._cancel_remote_prefetch(seq_id=None)
        tokens_to_abort: list[CancelToken] = []
        inflight_candidates: list[tuple[_QueuedUtterance, AudioGateResult | None, SessionSnapshot | None, ForegroundWindow, str]] = []
        bg_threads: list[threading.Thread] = []
        drained_capture_cmds: list[_CaptureCommand] = []
        pending_startup_winner: _StartupCancelWaiter | None = None
        seen_ids: set[int] = set()

        def _collect(task: _QueuedUtterance) -> None:
            if task.seq_id in seen_ids:
                return
            seen_ids.add(task.seq_id)
            tokens_to_abort.append(task.cancel_token)
            if task.origin_cancel_token is not None:
                tokens_to_abort.append(task.origin_cancel_token)
            st_cur = task.st
            inflight_candidates.append(
                (
                    task,
                    st_cur.gate if st_cur is not None else None,
                    st_cur.snap if st_cur is not None else None,
                    st_cur.win if st_cur is not None else task.origin_win,
                    st_cur.workspace_cwd if st_cur is not None else "",
                )
            )

        dp_logs: list[tuple[int, str]] = []
        with self._commit_cv:
            if self._close_deadline is None:
                self._close_deadline = deadline_after(DAEMON_CLOSE_BUDGET_SEC)
            self._stop_evt.set()
            self._pending_initial_silence_seq = -1
            self._pending_initial_silence_state = ""
            tokens_to_abort.append(self._root_cancel_token)
            if self._startup_session is not None:
                tokens_to_abort.append(self._startup_session.startup_tok)
                pending_startup_winner = self._startup_session.cancel_winner
            if self._origin_cancel_token is not None:
                tokens_to_abort.append(self._origin_cancel_token)
            while self._capture_q:
                drained_capture_cmds.append(self._capture_q.popleft())
            if self._capture_thread is not None:
                bg_threads.append(self._capture_thread)
            for t in self._pipeline_tasks:
                _collect(t)
            self._pipeline_tasks.clear()
            if (dp_th := self._deferred_paste.shutdown(through_seq=self.seq_id, disarmed_out=dp_logs)) is not None:
                bg_threads.append(dp_th)
            self._recompute_state_locked()
            bg_threads.extend(self._control_threads)
            bg_threads.extend(w for w in self._pipeline_workers if w is not None)
            tokens_to_abort.extend(self._control_cancel_tokens)
            self._commit_cv.notify_all()
            self._capture_cv.notify_all()
        self._deferred_paste.emit_disarmed_logs(dp_logs)
        with self._oauth_keepalive_lock:
            if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
                bg_threads.append(self._keepalive_thread)

        self._dismiss_initial_silence_toast(None, allow_during_shutdown=True, clear_timed=True)
        for pcmd in drained_capture_cmds:
            self._finish_capture_cmd(pcmd, {"ok": False, "error": "daemon stopping"})

        CancelToken.cancel_many(tokens_to_abort, "shutdown")
        if pending_startup_winner is not None:
            pending_startup_winner.resolve(
                {"ok": False, "error": "daemon stopping"},
                self._send_control_reply,
            )
        for task_c, gate_c, snap_c, win_c, ws_cwd_c in inflight_candidates:
            if task_c.cancel_token.is_cancelled() and task_c.cancel_token.reason == "cancelled":
                self._stash_task_wav_once(
                    task_c,
                    gate=gate_c,
                    snap=snap_c,
                    win=win_c,
                    workspace_cwd=ws_cwd_c,
                    allow_during_shutdown=True,
                )
        return bg_threads

    def handle_control(self, req: Mapping[str, Any]) -> dict[str, Any]:
        cmd = str(req.get("cmd") or "status")
        if cmd == "status":
            self._maybe_hot_reload_oauth_refiner(allow_codex_probe=False)
            is_ok_fn = getattr(self.platform, "is_shim_ok", None)
            shim_ok = (
                bool(is_ok_fn())
                if callable(is_ok_fn)
                else not bool(getattr(self.platform, "_shim_disabled", False))
            )
            raw_shim_err = str(getattr(self.platform, "last_shim_error", "") or "")
            shim_err = self._redact_str(raw_shim_err) if raw_shim_err else ""
            raw_hist = req.get("history")
            want_hist = raw_hist is not None and not isinstance(raw_hist, bool)
            with self._lock:
                cur_ref_for_sync = self.refiner
                cur_asr_for_sync = self.asr_provider
            if cur_asr_for_sync is not None:
                self._sync_codex_cli_asr_pipeline_status(cur_asr_for_sync)
            if cur_ref_for_sync is not None:
                self._sync_codex_cli_pipeline_status(cur_ref_for_sync)
            with self._lock:
                st_cur = self.state
                seq_cur = self.seq_id
                pending_cur = self._inflight_or_queued_count_locked()
                active_pipeline_snap = dict(self.active_pipeline)
                resolved_ref_snap = self.resolved_refiner_provider
                last_res_snap = dict(self.last_result)
                remote_hosts = (
                    rm.breaker_snapshot()
                    if (
                        self.cfg.remote.enabled
                        and (rm := getattr(self.tracker, "remote_manager", None)) is not None
                    )
                    else None
                )
                mem_snap = [dict(r) for r in self.recent_results] if want_hist else []
                recent_deliv_cnt = self._recent_deliveries.recoverable_count()
            hw_status: dict[str, int] | None = None
            try:
                hw_path = resolve_personal_hotwords_path(self.env)
                hw_summary = summarize_stage2_hotwords_budget(hw_path, env=self.env, use_cache=True)
                hw_status = hw_summary.as_safe_counts_dict()
            except Exception:
                hw_status = None
            if isinstance(self.platform, LinuxPlatform):
                sess = self.platform.session
                eff_scope = (self.cfg.hotkey.scope or "all").strip().lower() or "all"
                hotkey_status: dict[str, Any] = {
                    "backend": "linux_desktop",
                    "desktop": sess.desktop,
                    "session_kind": sess.kind,
                    "trigger_mode": "desktop_shortcut",
                    "scope": eff_scope,
                    "live_queried": False,
                }
                if sess.kind not in ("wayland", "x11") or sess.desktop not in ("gnome", "kde"):
                    hotkey_status["manual_required"] = True
            else:
                hotkey_status = {
                    "key": self.cfg.hotkey.key,
                    "trigger_mode": self.cfg.hotkey.trigger_mode,
                    "scope": self.cfg.hotkey.scope,
                }
            return build_daemon_status_response(
                runtime_dir=self.runtime_dir,
                req=req,
                build_id=self.build_id,
                state=st_cur,
                seq_id=seq_cur,
                pending_count=pending_cur,
                active_pipeline=active_pipeline_snap,
                resolved_refiner_provider=resolved_ref_snap,
                shim_ok=shim_ok,
                shim_error=shim_err,
                last_result=last_res_snap,
                remote_hosts=remote_hosts,
                mem_recent_results=mem_snap,
                hotwords=hw_status,
                archive=format_archive_status_dict(self.cfg.archive),
                hotkey=hotkey_status,
                config_sig=self.config_sig,
                config_path=self.config_path,
                recent_deliveries_count=recent_deliv_cnt,
            )
        if cmd in ("toggle", "rec_start", "rec_stop"):
            desktop_hotkey = bool(req.get("desktop_hotkey", False))
            tmux_socket = str(req.get("tmux_socket") or "").strip()
            tmux_pane = str(req.get("tmux_pane") or "").strip()
            tmux_client_tty = str(req.get("tmux_client_tty") or "").strip()
            if (tmux_pane or tmux_socket or tmux_client_tty) and callable(resolve_tmux := getattr(self.platform, "resolve_tmux_trigger", None)):
                win: ForegroundWindow | None = resolve_tmux(
                    tmux_socket=tmux_socket,
                    tmux_pane=tmux_pane,
                    tmux_client_tty=tmux_client_tty,
                )
            else:
                win = _window_from_mapping(req) if _has_window_fields(req) else None
            return self.handle_trigger(
                {"toggle": "toggle", "rec_start": "ptt_start", "rec_stop": "ptt_stop"}[cmd],
                win,
                no_paste=bool(req.get("no_paste")),
                silent_hud=bool(req.get("silent_hud")),
                loopback=bool(req.get("loopback")),
                from_hotkey=desktop_hotkey,
                desktop_hotkey=desktop_hotkey,
            )
        if cmd == "cancel":
            try:
                seq_val = _parse_optional_seq_id(req.get("seq_id"))
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            return self.handle_cancel(
                seq_id=seq_val,
                silent_hud=bool(req.get("silent_hud")),
                only_inflight=bool(req.get("only_inflight")),
            )
        if cmd == "selftest_wav":
            if self._stop_evt.is_set():
                return {"ok": False, "error": "daemon stopping"}
            if not self._selftest_lock.acquire(blocking=False):
                return {"ok": False, "error": "selftest_wav busy"}
            try:
                return self._execute_selftest_wav(req)
            finally:
                self._selftest_lock.release()
        if cmd == "probe_route":
            return self._execute_probe_route(req)
        if cmd == "copy_last":
            if req.get("list_only") is True or req.get("print_text") is True:
                return self._execute_copy_last(req)
            if self._stop_evt.is_set():
                return {"ok": False, "error": "daemon stopping", "error_code": "stopping"}
            if not self._copy_last_lock.acquire(blocking=False):
                return {"ok": False, "error": "copy_last busy", "error_code": "busy"}
            try:
                return self._execute_copy_last(req)
            finally:
                self._copy_last_lock.release()
        if cmd == "shutdown":
            raw_expected = req.get("expected_pid")
            if raw_expected is not None:
                if (
                    isinstance(raw_expected, bool)
                    or not isinstance(raw_expected, int)
                    or raw_expected <= 0
                ):
                    return {
                        "ok": False,
                        "error": "invalid expected_pid",
                        "pid": os.getpid(),
                    }
                cur_pid = os.getpid()
                if raw_expected != cur_pid:
                    return {
                        "ok": False,
                        "error": "pid_mismatch",
                        "pid": cur_pid,
                    }
            self._initiate_shutdown()
            return {"ok": True, "stopping": True}
        return {"ok": False, "error": f"unknown cmd: {cmd}"}

    def _make_probe_tracker(self) -> tuple[Any, bool]:
        return make_isolated_probe_tracker(self.tracker)

    @staticmethod
    def _safe_close_refiner_obj(ref: BaseRefiner | None) -> None:
        if ref is None:
            return
        try:
            ref.close()
        except Exception:
            pass

    def _safe_close_asr_provider(self) -> None:
        if (asr_close := getattr(self.asr_provider, "close", None)) is not None:
            try:
                asr_close()
            except Exception:
                pass

    def _acquire_asr_user(self) -> bool:
        with self._lock:
            if self._stop_evt.is_set() or self._asr_closed:
                return False
            self._asr_users += 1
            return True

    def _release_asr_user(self) -> None:
        do_close_asr = False
        with self._lock:
            self._asr_users = max(0, self._asr_users - 1)
            if (
                self._deferred_close_asr
                and self._asr_users == 0
                and not self._asr_closed
            ):
                self._asr_closed = True
                self._deferred_close_asr = False
                do_close_asr = True
        if do_close_asr:
            self._safe_close_asr_provider()

    def _safe_close_tracker(self) -> None:
        if (tr_close := getattr(self.tracker, "close", None)) is not None:
            try:
                tr_close()
            except Exception:
                pass

    def _pin_refiner_locked(self) -> BaseRefiner:
        ref = self.refiner
        self._refiner_users += 1
        rid = id(ref)
        self._refiner_instance_users[rid] = self._refiner_instance_users.get(rid, 0) + 1
        return ref

    def _collect_refiners_for_close_locked(self) -> list[BaseRefiner]:
        close_refiners: list[BaseRefiner] = []
        if not self._refiner_closed:
            if self._refiner_users == 0:
                self._refiner_closed = True
                self._deferred_close_refiner = False
                close_refiners.append(self.refiner)
                for r_obj in self._retiring_refiners.values():
                    if r_obj not in close_refiners:
                        close_refiners.append(r_obj)
                self._retiring_refiners.clear()
            else:
                self._deferred_close_refiner = True
                for rid, r_obj in list(self._retiring_refiners.items()):
                    if self._refiner_instance_users.get(rid, 0) == 0:
                        self._retiring_refiners.pop(rid, None)
                        close_refiners.append(r_obj)
        return close_refiners

    def _unpin_refiner_locked(self, ref: BaseRefiner) -> list[BaseRefiner]:
        close_objs: list[BaseRefiner] = []
        self._refiner_users = max(0, self._refiner_users - 1)
        rid = id(ref)
        rem = self._refiner_instance_users.get(rid, 0) - 1
        if rem <= 0:
            self._refiner_instance_users.pop(rid, None)
            if retired := self._retiring_refiners.pop(rid, None):
                close_objs.append(retired)
        else:
            self._refiner_instance_users[rid] = rem
        if (
            self._deferred_close_refiner
            and self._refiner_users == 0
            and not self._refiner_closed
        ):
            for obj in self._collect_refiners_for_close_locked():
                if obj not in close_objs:
                    close_objs.append(obj)
        return close_objs

    def _acquire_pinned_refiner(self) -> BaseRefiner | None:
        with self._lock:
            if self._stop_evt.is_set() or self._refiner_closed:
                return None
            return self._pin_refiner_locked()

    def _acquire_pinned_utterance_context(
        self,
    ) -> tuple[
        BaseRefiner | None,
        GeneralHistoryStore | None,
        RecentUtteranceBuffer | None,
        str,
        str,
        int,
    ]:
        with self._lock:
            if self._stop_evt.is_set() or self._refiner_closed:
                return None, None, None, "", "", self._general_history_gen
            ref = self._pin_refiner_locked()
            oauth_prof, oauth_sub = self._current_oauth_identity_locked()
            utt_history = self.general_history
            utt_recent: RecentUtteranceBuffer | None = self._recent_utterances
            if (
                not self._is_local_cli_single_hop_asr()
                and self._owns_refiner
                and (
                    self._general_history_identity_mismatch
                    or isinstance(ref, _UnavailableRefiner)
                    or (self.resolved_refiner_provider == "chatgpt" and not oauth_sub)
                )
            ):
                utt_history = None
                utt_recent = None
            return ref, utt_history, utt_recent, oauth_prof, oauth_sub, self._general_history_gen

    def _release_pinned_refiner(self, ref: BaseRefiner) -> None:
        with self._lock:
            close_objs = self._unpin_refiner_locked(ref)
        for obj in close_objs:
            self._safe_close_refiner_obj(obj)

    def _acquire_shared_resources(self, *, use_tracker: bool) -> bool:
        with self._lock:
            if self._stop_evt.is_set() or (use_tracker and self._tracker_closed):
                return False
            if use_tracker:
                self._tracker_users += 1
            return True

    def _release_shared_resources(
        self,
        *,
        use_refiner: bool,
        use_tracker: bool,
        refiner_obj: BaseRefiner | None = None,
    ) -> None:
        close_refiners: list[BaseRefiner] = []
        do_close_tracker = False
        with self._lock:
            if use_refiner:
                target_ref = refiner_obj if refiner_obj is not None else self.refiner
                close_refiners = self._unpin_refiner_locked(target_ref)
            if use_tracker:
                self._tracker_users = max(0, self._tracker_users - 1)
                if (
                    self._deferred_close_tracker
                    and self._tracker_users == 0
                    and not self._tracker_closed
                ):
                    self._tracker_closed = True
                    self._deferred_close_tracker = False
                    do_close_tracker = True
        for obj in close_refiners:
            self._safe_close_refiner_obj(obj)
        if do_close_tracker:
            self._safe_close_tracker()

    def _execute_selftest_wav(
        self,
        req: Mapping[str, Any],
        *,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
        peer_disconnected: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if self._stop_evt.is_set() or (cancel_token is not None and cancel_token.is_cancelled()):
            return {"ok": False, "error": "daemon stopping"}
        wav_path, origin_win, deliver, eff_deadline, err_msg = validate_selftest_wav_request(
            req, platform=self.platform, deadline=deadline
        )
        if err_msg or wav_path is None or origin_win is None:
            return {"ok": False, "error": err_msg or "invalid selftest_wav request"}

        known_cwds_snap = tuple(self.tracker.active_session_cwds())
        selftest_tracker, owns_tracker = self._make_probe_tracker()
        acquired_shared = False

        def _alloc_seq(no_diag: bool) -> int:
            if no_diag:
                return 0
            with self._lock:
                self.seq_id += 1
                return self.seq_id

        def _record_diag(summary: dict[str, Any]) -> None:
            with self._lock:
                st_snap = self._record_result_locked(summary)
            self._append_diag(st_snap)

        pinned_refiner: BaseRefiner | None = None
        acquired_asr = False
        acquired_tracker = False
        try:
            self._maybe_hot_reload_oauth_refiner()
            with self._lock:
                if (
                    self._stop_evt.is_set()
                    or self._refiner_closed
                    or self._asr_closed
                    or (not owns_tracker and self._tracker_closed)
                ):
                    return {"ok": False, "error": "daemon stopping"}
                if self._codex_audio_paused_by_oauth:
                    return {
                        "ok": False,
                        "error": _CODEX_AUDIO_OAUTH_PAUSED_REASON,
                        "ignored": "config_drift",
                    }
                pinned_refiner = self._pin_refiner_locked()
                self._asr_users += 1
                acquired_asr = True
                if not owns_tracker:
                    self._tracker_users += 1
                    acquired_tracker = True
            acquired_shared = True
            return run_selftest_wav_request(
                req,
                wav_path=wav_path,
                origin_win=origin_win,
                deliver=deliver,
                eff_deadline=eff_deadline,
                stop_evt=self._stop_evt,
                cancel_token=cancel_token,
                peer_disconnected=peer_disconnected,
                cfg=self.cfg,
                creds=self.creds,
                selftest_tracker=selftest_tracker,
                asr_provider=self.asr_provider,
                refiner=pinned_refiner,
                platform=self.platform,
                runtime_dir=self.runtime_dir,
                env=self.env,
                known_cwds_snap=known_cwds_snap,
                alloc_seq_fn=_alloc_seq,
                deliver_for_selftest_fn=self._deliver_for_selftest,
                build_summary_fn=lambda seq, res, dry: self._build_summary(
                    seq, res, dry_run=dry, audio_error=""
                ),
                record_diag_fn=_record_diag,
            )
        finally:
            if acquired_asr:
                self._sync_codex_cli_asr_pipeline_status(self.asr_provider)
                self._release_asr_user()
            if pinned_refiner is not None:
                self._sync_codex_cli_pipeline_status(pinned_refiner)
            if acquired_shared:
                self._release_shared_resources(
                    use_refiner=True,
                    use_tracker=acquired_tracker,
                    refiner_obj=pinned_refiner,
                )
            if owns_tracker:
                try:
                    selftest_tracker.close()
                except Exception:
                    pass

    def _execute_probe_route(
        self,
        req: Mapping[str, Any],
        *,
        cancel_token: CancelToken | None = None,
    ) -> dict[str, Any]:
        if self._stop_evt.is_set() or (cancel_token is not None and cancel_token.is_cancelled()):
            return {"ok": False, "error": "daemon stopping"}
        known_cwds_snap = tuple(self.tracker.active_session_cwds())
        probe_tracker, owns_tracker = self._make_probe_tracker()
        acquired_tracker = False
        try:
            if not owns_tracker:
                if not self._acquire_shared_resources(use_tracker=True):
                    return {"ok": False, "error": "daemon stopping"}
                acquired_tracker = True
            cancel_fn = (
                (lambda: self._stop_evt.is_set() or cancel_token.is_cancelled())
                if cancel_token is not None
                else self._stop_evt.is_set
            )
            return run_probe_route_request(
                req,
                cfg=self.cfg,
                env=self.env,
                probe_tracker=probe_tracker,
                platform=self.platform,
                known_cwds_snap=known_cwds_snap,
                cancel_fn=cancel_fn,
                cancel_token=cancel_token,
            )
        finally:
            if acquired_tracker:
                self._release_shared_resources(use_refiner=False, use_tracker=True)
            if owns_tracker:
                try:
                    probe_tracker.close()
                except Exception:
                    pass

    def _record_recent_delivery(self, st: _Stage1State, res: PipelineResult) -> bool:
        if not res.final_text or res.audio_source in ("selftest_wav", "probe_route"):
            return False
        paste = res.paste
        if paste is None or (not paste.pasted and not paste.clipboard):
            return False
        target_app = st.win.process or st.win.bundle_id or paste.fg_process
        deliv_status = "pasted" if paste.pasted else "copied"
        with self._lock:
            entry = self._recent_deliveries.record(
                res.final_text,
                seq_id=res.seq_id,
                ts=res.record_ts_iso,
                mode=res.mode,
                target_app=target_app,
                delivery_status=deliv_status,
                redact_fn=self._redact_str,
            )
        return bool(entry is not None and entry.recoverable)

    @staticmethod
    def _parse_copy_last_request(req: Mapping[str, Any]) -> tuple[int, bool, bool, str, str]:
        raw_list = req.get("list_only", False)
        raw_print = req.get("print_text", False)
        if not isinstance(raw_list, bool) or not isinstance(raw_print, bool):
            return 1, False, False, "list_only and print_text must be booleans", "invalid_request"
        if raw_list and raw_print:
            return 1, False, False, "list_only and print_text are mutually exclusive", "invalid_request"
        raw_idx = req.get("index", 1)
        if raw_idx is None:
            idx = 1
        elif isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx < 1:
            return 1, False, False, f"index must be a positive integer, got {raw_idx!r}", "invalid_index"
        else:
            idx = raw_idx
        return idx, raw_list, raw_print, "", ""

    _COPY_LAST_DEADLINE_MARGIN_SEC: float = 0.25

    def _execute_copy_last(
        self,
        req: Mapping[str, Any],
        *,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
        peer_disconnected: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        idx, list_only, print_text, err_msg, err_code = self._parse_copy_last_request(req)
        if err_msg:
            return {"ok": False, "error": err_msg, "error_code": err_code}

        raw_deadline = deadline
        if raw_deadline is None and not list_only and not print_text:
            try:
                parsed_timeout = _parse_optional_timeout_sec(req.get("timeout_sec"))
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "error_code": "invalid_request"}
            if parsed_timeout is not None:
                raw_deadline = time.monotonic() + parsed_timeout
        eff_deadline: float | None = None
        if not list_only and not print_text:
            now_mono = time.monotonic()
            if raw_deadline is None:
                raw_deadline = now_mono + COPY_LAST_IPC_TIMEOUT_SEC
            rem_client = raw_deadline - now_mono
            if rem_client <= 0.0:
                eff_deadline = raw_deadline
            else:
                # Deduct a small safety margin ahead of client timeout (with a smooth 50% floor
                # for very tight budgets) so bridge-side deadline clamping trips before caller timeout.
                eff_deadline = now_mono + max(
                    rem_client - self._COPY_LAST_DEADLINE_MARGIN_SEC,
                    rem_client * 0.5,
                )

        with self._lock:
            if self._stop_evt.is_set() or (cancel_token is not None and cancel_token.is_cancelled()):
                return {"ok": False, "error": "daemon stopping", "error_code": "stopping"}
            total_count = self._recent_deliveries.count()
            if list_only:
                return {
                    "ok": True,
                    "mode": "list",
                    "count": total_count,
                    "recoverable_count": self._recent_deliveries.recoverable_count(),
                    "max_slots": self._recent_deliveries.maxlen,
                    "items": self._recent_deliveries.list_metadata(),
                }
            if total_count == 0:
                return {
                    "ok": False,
                    "error": "no recent deliveries in memory",
                    "error_code": "empty",
                    "count": 0,
                }
            entry = self._recent_deliveries.get(idx)
            if entry is None:
                return {
                    "ok": False,
                    "error": f"index {idx} out of range (1..{total_count})",
                    "error_code": "out_of_range",
                    "count": total_count,
                }
            meta = entry.to_metadata_dict(idx)
            if entry.redacted:
                return {
                    "ok": False,
                    "error": f"entry #{idx} contained secrets and was not stored",
                    "error_code": "redacted",
                    "entry": meta,
                    "count": total_count,
                }
            if entry.oversized:
                return {
                    "ok": False,
                    "error": f"entry #{idx} exceeded the 256 KiB in-memory limit and was not stored",
                    "error_code": "oversized",
                    "entry": meta,
                    "count": total_count,
                }
            if print_text:
                return {
                    "ok": True,
                    "mode": "print",
                    "entry": meta,
                    "text": entry.text,
                    "count": total_count,
                }

        if self.platform is None:
            return {
                "ok": False,
                "clipboard": False,
                "error": "platform unavailable",
                "error_code": "platform_unavailable",
                "entry": meta,
                "count": total_count,
            }

        def _abort_reason() -> str:
            if self._stop_evt.is_set():
                return "shutdown"
            if cancel_token is not None and cancel_token.is_cancelled():
                return cancel_token.reason or "cancelled"
            if eff_deadline is not None and time.monotonic() >= eff_deadline:
                return "client_timeout"
            if peer_disconnected is not None and peer_disconnected():
                return "client_disconnected"
            return ""

        def _abort_resp(rsn: str) -> dict[str, Any]:
            return {
                "ok": False,
                "clipboard": False,
                "error": "daemon stopping" if rsn == "shutdown" else rsn,
                "error_code": rsn,
                "entry": meta,
                "count": total_count,
            }

        acquired_deliver = False
        dp_logs: list[tuple[int, str]] = []
        paste_out: PasteOutcome | None = None
        try:
            while True:
                if rsn := _abort_reason():
                    return _abort_resp(rsn)
                wait_step = 0.05
                if eff_deadline is not None:
                    rem_dl = eff_deadline - time.monotonic()
                    if rem_dl <= 0.0:
                        return _abort_resp("client_timeout")
                    wait_step = min(wait_step, rem_dl)
                if self._deliver_lock.acquire(timeout=wait_step):
                    acquired_deliver = True
                    break

            if rsn := _abort_reason():
                return _abort_resp(rsn)

            committed_box = [False]

            def _is_aborted() -> bool:
                return (not committed_box[0]) and bool(_abort_reason())

            def _before_commit() -> bool:
                if committed_box[0]:
                    return True
                if _abort_reason():
                    return False
                committed_box[0] = True
                return True

            extra_deliv_kw: dict[str, Any] = {}
            if (
                cancel_token is not None
                and getattr(self.platform.deliver_text, "_accepts_cancel_token", False) is True
            ):
                extra_deliv_kw["cancel_token"] = cancel_token
            if (
                eff_deadline is not None
                and getattr(self.platform.deliver_text, "_accepts_deadline", False) is True
            ):
                extra_deliv_kw["deadline"] = eff_deadline

            try:
                paste_out = self.platform.deliver_text(
                    entry.text,
                    seq_id=entry.seq_id,
                    target_hwnd=0,
                    origin_window=ForegroundWindow(),
                    clipboard_only=True,
                    suppress_beep=lambda: True,
                    is_cancelled=_is_aborted,
                    before_clipboard_write=lambda: self._wait_clipboard_settle(
                        cancel_token,
                        is_cancelled=_is_aborted,
                        deadline=eff_deadline,
                    ),
                    before_commit=_before_commit,
                    **extra_deliv_kw,
                )
            except OperationCancelled as cancel_exc:
                return _abort_resp(cancel_exc.reason or _abort_reason() or "cancelled")
            except Exception as exc:
                return {
                    "ok": False,
                    "clipboard": False,
                    "error": self._redact(exc),
                    "error_code": "clipboard_failed",
                    "entry": meta,
                    "count": total_count,
                }

            if paste_out.consumed_fallback_ids:
                self._deferred_paste.note_consumed_fallback_ids(
                    paste_out.consumed_fallback_ids,
                    shim_instance_id=paste_out.shim_instance_id,
                )
            if paste_out.clipboard or paste_out.reason == "shim_paste_unconfirmed":
                self._deferred_paste.cancel_matching(
                    entry.seq_id,
                    reason="copy_last",
                    disarmed_out=dp_logs,
                )
        finally:
            if acquired_deliver:
                self._deliver_lock.release()
            if dp_logs:
                self._deferred_paste.emit_disarmed_logs(dp_logs)

        assert paste_out is not None
        if paste_out.clipboard:
            return {
                "ok": True,
                "mode": "clipboard",
                "clipboard": True,
                "entry": meta,
                "count": total_count,
            }
        if paste_out.reason == "cancelled":
            return _abort_resp(_abort_reason() or "cancelled")
        if paste_out.reason == "shim_paste_unconfirmed":
            return {
                "ok": False,
                "clipboard": False,
                "error": "clipboard write unconfirmed (shim_paste_unconfirmed)",
                "error_code": "shim_paste_unconfirmed",
                "entry": meta,
                "count": total_count,
            }
        fail_code = str(paste_out.reason or "clipboard_failed").strip() or "clipboard_failed"
        return {
            "ok": False,
            "clipboard": False,
            "error": f"clipboard write failed ({fail_code})",
            "error_code": fail_code,
            "entry": meta,
            "count": total_count,
        }

    def _send_control_reply(self, conn: socket.socket, resp: Mapping[str, Any]) -> None:
        send_control_reply(conn, resp)

    def _dispatch_control_async(
        self,
        conn: socket.socket,
        req: Mapping[str, Any],
        *,
        cmd: str,
    ) -> bool:
        if self._stop_evt.is_set():
            self._send_control_reply(conn, {"ok": False, "error": "daemon stopping"})
            return False
        is_selftest = cmd == "selftest_wav"
        is_copy_last = cmd == "copy_last"
        req_deadline: float | None = None
        if is_selftest or is_copy_last:
            try:
                parsed_timeout = _parse_optional_timeout_sec(req.get("timeout_sec"))
            except ValueError as exc:
                err_resp: dict[str, Any] = {"ok": False, "error": str(exc)}
                if is_copy_last:
                    err_resp["error_code"] = "invalid_request"
                self._send_control_reply(conn, err_resp)
                return False
            if parsed_timeout is not None:
                req_deadline = time.monotonic() + parsed_timeout
        gate = (
            self._selftest_lock
            if is_selftest
            else (self._copy_last_lock if is_copy_last else self._probe_sem)
        )
        if not gate.acquire(blocking=False):
            busy_resp: dict[str, Any] = {"ok": False, "error": f"{cmd} busy"}
            if is_copy_last:
                busy_resp["error_code"] = "busy"
            self._send_control_reply(conn, busy_resp)
            return False
        gate_held = True

        def _release_gate() -> None:
            nonlocal gate_held
            if gate_held:
                gate_held = False
                gate.release()

        cancel_tok = CancelToken()
        th: threading.Thread | None = None
        try:
            conn_closed_evt = threading.Event()

            def _peer_disconnected() -> bool:
                return conn_closed_evt.is_set() or _is_control_peer_disconnected(conn)

            def _worker() -> None:
                released = False
                try:
                    try:
                        if is_selftest:
                            resp = self._execute_selftest_wav(
                                req,
                                cancel_token=cancel_tok,
                                deadline=req_deadline,
                                peer_disconnected=_peer_disconnected,
                            )
                        elif is_copy_last:
                            resp = self._execute_copy_last(
                                req,
                                cancel_token=cancel_tok,
                                deadline=req_deadline,
                                peer_disconnected=_peer_disconnected,
                            )
                        else:
                            resp = self._execute_probe_route(req, cancel_token=cancel_tok)
                    except OperationCancelled as cancel_exc:
                        rsn = cancel_exc.reason or "cancelled"
                        resp = {"ok": False, "error": "daemon stopping" if rsn == "shutdown" else rsn}
                    except Exception as exc:
                        resp = {"ok": False, "error": self._redact(exc)}
                    with self._lock:
                        self._control_cancel_tokens.discard(cancel_tok)
                    gate.release()
                    released = True
                    self._send_control_reply(conn, resp)
                finally:
                    conn_closed_evt.set()
                    try:
                        conn.close()
                    except OSError:
                        pass
                    with self._lock:
                        self._control_threads.discard(threading.current_thread())
                        self._control_cancel_tokens.discard(cancel_tok)
                    if not released:
                        gate.release()

            th = threading.Thread(
                target=_worker,
                name=(
                    "avi-selftest-wav"
                    if is_selftest
                    else ("avi-copy-last" if is_copy_last else "avi-probe-route")
                ),
                daemon=True,
            )
            stopping = False
            with self._lock:
                if self._stop_evt.is_set():
                    stopping = True
                else:
                    self._control_threads = {t for t in self._control_threads if t.is_alive()}
                    self._control_threads.add(th)
                    self._control_cancel_tokens.add(cancel_tok)
            if stopping:
                _release_gate()
                self._send_control_reply(conn, {"ok": False, "error": "daemon stopping"})
                return False
            th.start()
            gate_held = False
            return True
        except Exception as exc:
            with self._lock:
                if th is not None:
                    self._control_threads.discard(th)
                self._control_cancel_tokens.discard(cancel_tok)
            _release_gate()
            self._send_control_reply(conn, {"ok": False, "error": self._redact(exc)})
            return False
        finally:
            _release_gate()

    def _handle_power_resume(self, m: Mapping[str, Any] | None = None) -> dict[str, Any]:
        _ = m
        dp_logs: list[tuple[int, str]] = []
        wake_stop_seq: int | None = None
        with self._lock:
            now = self.clock_fn()
            self._deferred_paste.invalidate_through(
                self.seq_id, reason="power_resume", disarmed_out=dp_logs
            )
            cur_ref = self.refiner
            self._last_trigger_ts = -1e9
            self._clipboard_busy_until = -1e9
            if self._recording_active:
                if (
                    not self._stop_evt.is_set()
                    and self._recording_trigger_action == "toggle"
                    and self._recording_seq_id > 0
                ):
                    wake_stop_seq = self._recording_seq_id
            else:
                self._origin_win = ForegroundWindow()
                keep_lost_absorb = (
                    self._recorder_lost_seq > 0
                    and self._rec_seq_id == self._recorder_lost_seq
                    and not self._recorder_lost_stop_absorbed
                    and (
                        self._is_seq_inflight_locked(self._recorder_lost_seq)
                        or (
                            self._recorder_lost_ts > -1e8
                            and now < self._recorder_lost_ts + 1.5
                        )
                    )
                )
                if not keep_lost_absorb:
                    self._recorder_lost_seq = -1
                    self._recorder_lost_start_ts = -1e9
                    self._recorder_lost_ts = -1e9
                    self._recorder_lost_stop_absorbed = False
                keep_auto_absorb = (
                    self._auto_stop_seq > 0
                    and self._rec_seq_id == self._auto_stop_seq
                    and not self._auto_stop_absorbed
                    and self._auto_stop_ts > -1e8
                    and now < self._auto_stop_ts + 1.5
                )
                if not keep_auto_absorb:
                    self._auto_stop_seq = -1
                    self._auto_stop_start_ts = -1e9
                    self._auto_stop_ts = -1e9
                    self._auto_stop_absorbed = False
        self._deferred_paste.emit_disarmed_logs(dp_logs)
        shared_evicted = evict_all_keepalive_connections()
        asr_evicted = 0
        if callable(asr_evict_fn := getattr(self.asr_provider, "evict_connections", None)):
            try:
                asr_evicted = int(asr_evict_fn() or 0)
            except Exception:
                pass
        refiner_evicted = 0
        if callable(evict_fn := getattr(cur_ref, "evict_connections", None)):
            try:
                refiner_evicted = int(evict_fn() or 0)
            except Exception:
                pass
        if wake_stop_seq is not None:
            self._enqueue_trigger_cmd(
                "toggle",
                expected_seq_id=wake_stop_seq,
                stop_reason="power_resume",
                wait=False,
            )
            self._log_info(
                f"power_resume handled (evicted_shared={shared_evicted}, evicted_asr={asr_evicted}, evicted_refiner={refiner_evicted}, auto_finish_seq={wake_stop_seq})"
            )
        else:
            self._log_info(
                f"power_resume handled (evicted_shared={shared_evicted}, evicted_asr={asr_evicted}, evicted_refiner={refiner_evicted})"
            )
        res: dict[str, Any] = {
            "ok": True,
            "evicted_shared": shared_evicted,
            "evicted_asr": asr_evicted,
            "evicted_refiner": refiner_evicted,
        }
        if wake_stop_seq is not None:
            res["auto_finish_seq"] = wake_stop_seq
        return res

    def _exec_shim_disconnected_on_lane(
        self, *, shim_id: int, arrival_ts: float | None = None
    ) -> dict[str, Any]:
        target_seq: int | None = None
        cur_shim_id = self._current_platform_shim_instance_id()
        dp_logs: list[tuple[int, str]] = []
        with self._lock:
            stale_disconnect = (cur_shim_id > 0 and shim_id < cur_shim_id) or (
                self._deferred_paste.max_shim_instance_id() > shim_id
            )
            if stale_disconnect:
                self._deferred_paste.disarm_shim_through(
                    shim_id, reason="shim_disconnected", disarmed_out=dp_logs
                )
            else:
                self._deferred_paste.invalidate_through(
                    self.seq_id,
                    reason="shim_disconnected",
                    max_shim_instance_id=shim_id,
                    disarmed_out=dp_logs,
                )
            if (
                not self._stop_evt.is_set()
                and self._recording_active
                and self._recording_trigger_action == "ptt_start"
                and self._recording_shim_id > 0
                and shim_id == self._recording_shim_id
            ):
                target_seq = self._recording_seq_id
        self._deferred_paste.emit_disarmed_logs(dp_logs)
        if target_seq is None:
            return {"ok": True, "ignored": "not_matching_ptt"}
        self._log_info(
            f"shim disconnected during active PTT (seq={target_seq}, shim_id={shim_id}); auto-stopping PTT recording"
        )
        return self._exec_trigger_on_lane(
            "ptt_stop",
            expected_seq_id=target_seq,
            arrival_ts=arrival_ts,
        )

    def _handle_shim_disconnected(
        self, m: Mapping[str, Any], *, wait: bool = True
    ) -> dict[str, Any]:
        raw_sid = m.get("_shim_instance_id")
        shim_id = (
            int(raw_sid)
            if isinstance(raw_sid, int) and not isinstance(raw_sid, bool) and raw_sid > 0
            else 0
        )
        if shim_id <= 0:
            return {"ok": True, "ignored": "not_matching_ptt"}
        ok, resp, err = self._enqueue_capture_cmd(
            "shim_disconnected",
            {"shim_id": shim_id, "arrival_ts": self.clock_fn()},
            wait=wait,
        )
        if not ok:
            return resp if resp is not None else {"ok": False, "error": err or "daemon stopping"}
        return resp if resp is not None else {"ok": True, "queued": True}

    def _on_platform_event_async(self, m: Mapping[str, Any]) -> None:
        self._on_platform_event(m, wait=False)

    def _on_platform_event(
        self, m: Mapping[str, Any], *, wait: bool | None = None
    ) -> None:
        if wait is None:
            cur = threading.current_thread()
            ev_worker = getattr(self.platform, "_event_worker", None)
            eff_wait = cur is not ev_worker and cur is not self._capture_thread
        else:
            eff_wait = bool(wait)
        ev = str(m.get("event") or "")
        if ev in ("toggle", "ptt_start", "ptt_stop", "ptt_cancel"):
            raw_sid = m.get("_shim_instance_id")
            shim_id = (
                int(raw_sid)
                if isinstance(raw_sid, int) and not isinstance(raw_sid, bool) and raw_sid > 0
                else 0
            )
            win = _window_from_mapping(m)
            if (
                ev in ("toggle", "ptt_start")
                and any(
                    k in m
                    for k in ("hwnd", "process", "title", "bundle_id", "surface_id", "tty", "tmux_pane")
                )
                and win.hwnd <= 0
                and not win.process
                and not win.title
                and not win.bundle_id
                and not win.surface_id
                and not win.tty
                and not win.tmux_pane
            ):
                # Native hotkey sampled the foreground window and got empty identity:
                # mark origin_drifted=True so _OriginWindowProbe never re-samples a later window B.
                win = replace(win, origin_drifted=True)
            self._enqueue_trigger_cmd(
                ev,
                win,
                from_hotkey=True,
                shim_instance_id=shim_id,
                wait=eff_wait,
            )
        elif ev == "shim_disconnected":
            self._handle_shim_disconnected(m, wait=eff_wait)
        elif ev == "hold_cancel":
            self._enqueue_cancel_cmd(
                yield_window=_window_from_mapping(m),
                from_hold_cancel=True,
                wait=eff_wait,
            )
        elif ev == "cancel":
            try:
                seq_val = _parse_optional_seq_id(m.get("seq_id"))
            except ValueError:
                return
            self._enqueue_cancel_cmd(seq_id=seq_val, wait=eff_wait)
        elif ev == "power_resume":
            self._handle_power_resume(m)
        elif ev == "session_inactive":
            dp_logs: list[tuple[int, str]] = []
            with self._lock:
                self._deferred_paste.invalidate_through(
                    self.seq_id, reason="session_inactive", disarmed_out=dp_logs
                )
            self._deferred_paste.emit_disarmed_logs(dp_logs)

    def _exec_control_ipc_on_lane(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        req = payload["req"]
        arrival_ts = float(payload["arrival_ts"])
        cmd = str(req.get("cmd") or "")
        desktop_hotkey = bool(req.get("desktop_hotkey", False))
        tmux_socket = str(req.get("tmux_socket") or "").strip()
        tmux_pane = str(req.get("tmux_pane") or "").strip()
        tmux_client_tty = str(req.get("tmux_client_tty") or "").strip()
        if (tmux_pane or tmux_socket or tmux_client_tty) and callable(
            resolve_tmux := getattr(self.platform, "resolve_tmux_trigger", None)
        ):
            win: ForegroundWindow | None = resolve_tmux(
                tmux_socket=tmux_socket,
                tmux_pane=tmux_pane,
                tmux_client_tty=tmux_client_tty,
            )
        else:
            win = _window_from_mapping(req) if _has_window_fields(req) else None
        return self._exec_trigger_on_lane(
            {"toggle": "toggle", "rec_start": "ptt_start", "rec_stop": "ptt_stop"}[cmd],
            win,
            no_paste=bool(req.get("no_paste")),
            silent_hud=bool(req.get("silent_hud")),
            loopback=bool(req.get("loopback")),
            from_hotkey=desktop_hotkey,
            desktop_hotkey=desktop_hotkey,
            arrival_ts=arrival_ts,
        )

    def _dispatch_control_trigger(self, conn: socket.socket, req: dict[str, Any]) -> bool:
        cmd = str(req.get("cmd") or "")
        if cmd == "cancel":
            try:
                seq_val = _parse_optional_seq_id(req.get("seq_id"))
            except ValueError as exc:
                self._send_control_reply(conn, {"ok": False, "error": str(exc)})
                return False
            silent_hud = bool(req.get("silent_hud"))
            only_inflight = bool(req.get("only_inflight"))
            arrival_ts = self.clock_fn()
            ok, hit, _, _, err = self._enqueue_or_fast_cancel_startup(
                kind="cancel",
                payload={
                    "seq_id": seq_val,
                    "silent_hud": silent_hud,
                    "only_inflight": only_inflight,
                    "yield_window": None,
                    "from_hold_cancel": False,
                    "arrival_ts": arrival_ts,
                },
                wait=False,
                conn=conn,
                enforce_queue_limit=True,
                seq_id=seq_val,
                silent_hud=silent_hud,
                only_inflight=only_inflight,
                arrival_ts=arrival_ts,
            )
            if ok or hit:
                return True
            self._send_control_reply(conn, {"ok": False, "error": err or "daemon stopping"})
            return False

        ok, _, err = self._enqueue_capture_cmd(
            "control_ipc",
            {"req": req, "arrival_ts": self.clock_fn()},
            wait=False,
            conn=conn,
            enforce_queue_limit=True,
        )
        if ok:
            return True
        self._send_control_reply(conn, {"ok": False, "error": err or "daemon stopping"})
        return False

    def _handle_control_client(self, conn: socket.socket) -> None:
        handed_off = False
        authenticated = False
        ctrl = self._ctrl_server
        try:
            if ctrl is not None:
                req = ctrl.read_request(conn)
            else:
                raw = _recv_control_request_line(
                    conn,
                    max_bytes=CONTROL_REQUEST_MAX_BYTES,
                    timeout_sec=CONTROL_REQUEST_READ_TIMEOUT_SEC,
                )
                parsed = json.loads(raw) if raw else {}
                req = parsed if isinstance(parsed, dict) else {}
            authenticated = True
            cmd = str(req.get("cmd") or "status")
            if cmd in ("selftest_wav", "probe_route") or (
                cmd == "copy_last"
                and req.get("list_only") is not True
                and req.get("print_text") is not True
            ):
                handed_off = self._dispatch_control_async(conn, req, cmd=cmd)
            elif cmd in ("toggle", "rec_start", "rec_stop", "cancel"):
                handed_off = self._dispatch_control_trigger(conn, req)
            else:
                resp = self.handle_control(req)
                self._send_control_reply(conn, resp)
        except ControlAuthError:
            return
        except Exception as exc:
            if not authenticated and ctrl is not None and ctrl.is_tcp:
                return
            self._send_control_reply(conn, {"ok": False, "error": self._redact(exc)})
        finally:
            if not handed_off:
                try:
                    conn.close()
                except OSError:
                    pass

    def _lock_close_deadline(self) -> float:
        """Create and lock the unique monotonic close deadline on first shutdown entry."""
        with self._lock:
            if self._close_deadline is None:
                self._close_deadline = deadline_after(DAEMON_CLOSE_BUDGET_SEC)
            return self._close_deadline

    def request_urgent_shutdown(self) -> None:
        """Accelerate an in-progress shutdown (e.g. on SIGTERM) by skipping optional archive waits."""
        self._shutdown_urgent_evt.set()
        self._stop_evt.set()

    def serve_forever(self) -> None:
        sig_stop = threading.Event()
        is_main = threading.current_thread() is threading.main_thread()

        def _on_sigint(*_args: Any) -> None:
            sig_stop.set()
            self._stop_evt.set()

        def _on_sigterm(*_args: Any) -> None:
            if self._stop_evt.is_set() or sig_stop.is_set():
                self._shutdown_urgent_evt.set()
            sig_stop.set()
            self._stop_evt.set()

        prev_int = signal.signal(signal.SIGINT, _on_sigint) if is_main else None
        prev_term = signal.signal(signal.SIGTERM, _on_sigterm) if is_main else None
        hup_sig = getattr(signal, "SIGHUP", None)
        prev_hup = None
        if is_main and hup_sig is not None and signal.getsignal(hup_sig) != signal.SIG_IGN:
            prev_hup = signal.signal(hup_sig, _on_sigterm)
        restore_log_bridge: Callable[[], None] | None = None
        try:
            ctrl = ControlServer(self.runtime_dir, sock_path=self.sock_path)
            ctrl.validate_endpoint()
            self.acquire_lock()
            restore_log_bridge = _attach_daemon_log_bridge(self._log_line)
            self._startup_general_history_after_lock()
            ctrl.cleanup_stale()
            self._ctrl_server = ctrl
            write_daemon_pid_file(self.pid_path)
            if self._stop_evt.is_set() or sig_stop.is_set():
                return
            self.platform.start_event_listener(
                self._on_platform_event_async, stop_evt=self._stop_evt
            )
            if self._stop_evt.is_set() or sig_stop.is_set():
                return
            ctrl.start()
            self._srv_sock = ctrl.socket
            self._log_info(
                f"daemon ready pid={os.getpid()} version={__version__} build_id={self.build_id}"
            )
            asr_pipe_ready = (
                self.active_pipeline.get("asr")
                if isinstance(self.active_pipeline, Mapping)
                else None
            )
            if (
                isinstance(asr_pipe_ready, Mapping)
                and asr_pipe_ready.get("provider") == "codex-cli"
                and asr_pipe_ready.get("ready") is not False
            ):
                self._log_info(
                    format_codex_cli_audio_quota_notice(asr_pipe_ready.get("quota_estimate"))
                )
            if (
                self.cfg.refiner.provider.strip().lower() == "auto"
                and self.resolved_refiner_provider == "off"
                and not _is_single_hop_asr_provider(self.asr_provider)
            ):
                self._log_info(
                    "refiner=auto found no Stage 2 credentials; "
                    "delivering Stage 1 ASR transcripts directly."
                )
            while not self._stop_evt.is_set() and not sig_stop.is_set():
                try: conn, _ = ctrl.accept()
                except socket.timeout:
                    if self._stop_evt.is_set() or sig_stop.is_set():
                        break
                    self._maybe_rotate_daemon_log()
                    self._maybe_prune_failed_audio()
                    self._maybe_oauth_keepalive()
                    self._maybe_recover_shim()
                    continue
                except (ConnectionAbortedError, ConnectionResetError, InterruptedError):
                    continue
                except OSError: break
                self._handle_control_client(conn)
        finally:
            try:
                try:
                    self._lock_close_deadline()
                    self.close()
                finally:
                    if restore_log_bridge is not None:
                        restore_log_bridge()
            finally:
                if is_main and prev_int is not None:
                    signal.signal(signal.SIGINT, prev_int)
                if is_main and prev_term is not None:
                    signal.signal(signal.SIGTERM, prev_term)
                if is_main and hup_sig is not None and prev_hup is not None:
                    signal.signal(hup_sig, prev_hup)

    def _register_archive_thread(self, th: threading.Thread) -> None:
        with self._lock:
            self._archive_threads = {t for t in self._archive_threads if t.is_alive()}
            self._archive_threads.add(th)

    def wait_pending_archives(
        self,
        timeout_sec: float = 4.0,
        *,
        abort_evt: threading.Event | None = None,
    ) -> None:
        eff_abort = abort_evt if abort_evt is not None else self._shutdown_urgent_evt
        if eff_abort.is_set():
            return
        with self._lock:
            pending = [t for t in self._archive_threads if t.is_alive()]
        if pending:
            wait_recording_archives(pending, timeout_sec=timeout_sec, abort_evt=eff_abort)
        with self._lock:
            self._archive_threads = {t for t in self._archive_threads if t.is_alive()}

    def _close_platform(self, close_deadline: float) -> None:
        self.platform.close(deadline=close_deadline)

    def close(self) -> None:
        try:
            self._stop_evt.set()
            if callable(begin_shutdown := getattr(self.platform, "begin_shutdown", None)):
                try:
                    begin_shutdown()
                except Exception:
                    pass
            close_dl = self._lock_close_deadline()
            ctrl, self._ctrl_server = self._ctrl_server, None
            if ctrl is not None:
                ctrl.close(remove_endpoint=self._owns_runtime_files)
                self._srv_sock = None
            elif self._srv_sock is not None:
                try: self._srv_sock.close()
                except OSError: pass
                self._srv_sock = None
            if self._owns_runtime_files:
                for rt_file in (self.control_endpoint_path, self.pid_path):
                    try:
                        rt_file.unlink(missing_ok=True)
                    except OSError:
                        pass
            bg_threads = self._initiate_shutdown()
            non_platform_dl = max(time.monotonic(), close_dl - _PLATFORM_CLOSE_RESERVE_SEC)
            join_deadline = min(time.monotonic() + _CLOSE_JOIN_TIMEOUT_SEC, non_platform_dl)
            cur_th = threading.current_thread()
            for th in bg_threads:
                if self._shutdown_urgent_evt.is_set():
                    break
                if (rem := join_deadline - time.monotonic()) <= 0:
                    break
                if th.is_alive() and th is not cur_th:
                    while th.is_alive():
                        if self._shutdown_urgent_evt.is_set():
                            break
                        rem = join_deadline - time.monotonic()
                        if rem <= 0:
                            break
                        th.join(timeout=min(0.05, rem))
            # Freeze and flush personal dictation history unconditionally (even on urgent
            # SIGTERM), strictly before archive waits, platform close, and lock release.
            try:
                self._flush_general_history_on_close()
            except Exception as exc:  # pragma: no cover - defensive shutdown barrier
                self._log_info(f"general_history close flush skipped: {self._redact(exc)}")
            close_refiners: list[BaseRefiner] = []
            do_close_asr = False
            do_close_tracker = False
            with self._lock:
                close_refiners = self._collect_refiners_for_close_locked()
                if not self._asr_closed:
                    if self._asr_users == 0:
                        self._asr_closed = True
                        self._deferred_close_asr = False
                        do_close_asr = True
                    else:
                        self._deferred_close_asr = True
                if not self._tracker_closed:
                    if self._tracker_users == 0:
                        self._tracker_closed = True
                        self._deferred_close_tracker = False
                        do_close_tracker = True
                    else:
                        self._deferred_close_tracker = True
            for obj in close_refiners:
                self._safe_close_refiner_obj(obj)
            if do_close_asr:
                self._safe_close_asr_provider()
            if do_close_tracker:
                self._safe_close_tracker()
            # Deliberate exception: if an active control worker still holds shared refiner/tracker
            # past the bounded join deadline, defer final close() to that worker's finally block
            # so shutdown stays bounded while preventing both mid-use teardown and resource leaks.
            if not self._shutdown_urgent_evt.is_set():
                archive_rem = max(0.0, (close_dl - _PLATFORM_CLOSE_RESERVE_SEC) - time.monotonic())
                if archive_rem > 0.0:
                    self.wait_pending_archives(
                        timeout_sec=min(4.5, archive_rem),
                        abort_evt=self._shutdown_urgent_evt,
                    )
            self._close_platform(close_dl)
        finally:
            try:
                self._flush_general_history_on_close()
            except Exception:  # pragma: no cover - defensive shutdown barrier
                pass
            try:
                self._history_persistence.close_and_release()
            except Exception:  # pragma: no cover - defensive shutdown barrier
                pass
            # Never unlink daemon.lock: unlinking causes a classic inode race allowing two concurrent daemons.
            lock_fd, self._lock_fd = self._lock_fd, None
            self._owns_runtime_files = False
            release_daemon_lock(lock_fd)

    stop = close
