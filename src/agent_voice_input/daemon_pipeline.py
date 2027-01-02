"""Single-shot voice pipeline, Stage 1/2 context & ASR helpers, routing probes, and selftest runners."""
from __future__ import annotations

from collections import deque
import concurrent.futures
import contextlib
from dataclasses import dataclass, field, replace
import hashlib
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from . import __version__
from ._remote_probe import _is_broad_or_unsafe_workspace_dir
from .app_scope import (
    classify_window_category,
    is_antigravity_ide_window,
    is_claude_desktop_window,
    is_codex_desktop_window,
    is_grokbot_desktop_window,
    is_remote_ide_window,
    is_terminal_window,
    normalize_app_token,
)
from .asr_base import (
    AsrError,
    AsrRechunkRequiredError,
    BaseAsrProvider,
    cap_asr_retry_reasons,
)
from .asr_providers import (
    ChatAudioAsrProvider,
    GeminiAudioProvider,
    create_asr_provider,
)
from .audio_proc import (
    AudioGateResult,
    DEFAULT_MAX_CHUNK_SEC,
    FAILED_AUDIO_MAX_AGE_SEC,
    SINGLE_HOP_MAX_CHUNK_SEC,
    get_failed_audio_dir,
    inspect_wav_chunks,
    process_wav,
    save_failed_audio,
    spawn_utterance_archive,
    wait_recording_archives,
)
from .cancel import CancelToken, OperationCancelled, deadline_after, remaining, wait_event
from .config import (
    AudioConfig,
    Config,
    ProviderCredentials,
    redact_secrets,
    resolve_app_home_dir,
    resolve_archive_audio_dir,
    resolve_archive_transcripts_dir,
    resolve_credentials,
)
from .control_ipc import (
    _has_window_fields,
    _parse_optional_timeout_sec,
    _resolve_control_origin_window,
    compute_package_build_id,
    format_local_iso_ts,
    generate_utterance_id,
)
from .general_history import GeneralHistoryStore, normalize_app_bucket_id
from .hotwords import (
    HotwordEntry,
    load_hotwords_table,
    order_stage1_entries,
    order_stage2_entries,
    resolve_personal_hotwords_path,
)
from .hotwords_budget import (
    format_dynamic_tail_vocabulary,
    format_stage2_vocabulary_hints_with_overflow,
    recall_stage2_overflow_vocabulary_hints,
)
from .hud import (
    format_asr_error_hud_text,
    is_toast_hud_state,
    resolve_ui_language,
)
from .inline_hotwords import (
    InlineHotwordApplyResult,
    InlineHotwordParseResult,
    LOCK_BUSY_SKIPPED_REASON,
    PARSE_REJECT_REASON_CODES,
    RecentUtterance,
    RecentUtteranceBuffer,
    SECRET_REJECTED_REASON,
    _contains_secret,
    apply_inline_hotword_ops,
    cap_inline_hotword_reasons,
    format_inline_hotwords_system_toast,
    format_inline_hotwords_toast,
)
from .llm_common import AsrResult
from .platform_common import (
    ForegroundWindow,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteOutcome,
)
from .refiner import create_refiner
from .refiner_core import (
    BaseRefiner,
    NoopRefiner,
    RefinerResult,
    attach_single_hop_context,
    build_refiner_context_chunks,
    sanitize_model_display,
)
from .remote_ssh import RemoteSshManager
from .session_ctx import SessionTracker
from .session_model import SessionSnapshot, parse_window_title_hint
from .workspace_agy import (
    _AGY_DESKTOP_REJECT_TITLES,
    resolve_antigravity_ide_session,
    resolve_antigravity_ide_session_by_title,
)
from .workspace_claude import (
    _parse_claude_desktop_page_url,
    resolve_claude_desktop_session_by_title,
)
from .workspace_codex import resolve_codex_desktop_session_by_title
from .workspace_grokbot import (
    GrokbotSelection,
    _account_scope_digest,
    read_grokbot_selection,
    resolve_grokbot_desktop_session,
)
from .workspace_ctx import (
    _dedupe_hotwords_ci,
    _effective_is_wsl,
    _resolve_safe_local_dir,
    resolve_ide_workspace_cwd,
    sanitize_matched_by_value,
)

MAX_ASR_CHUNK_CONCURRENCY: int = 2
ASR_CHUNK_ABORT_GRACE_SEC: float = 0.25
MAX_PENDING_UTTERANCES: int = 8
PIPELINE_MAX_CONCURRENCY: int = 2
MAX_STAGE2_CONCURRENCY: int = PIPELINE_MAX_CONCURRENCY
DEFAULT_PASTE_SETTLE_SEC: float = 0.15
RECENT_DELIVERY_MAXLEN: int = 5
RECENT_DELIVERY_MAX_BYTES: int = 256 * 1024  # 256 KiB UTF-8 per entry


@dataclass(frozen=True, slots=True)
class RecentDeliveryEntry:
    """In-memory snapshot of one delivered utterance for ``copy-last`` (never persisted to disk)."""

    seq_id: int
    ts: str
    chars: int
    mode: str
    target_app: str
    delivery_status: str
    text: str = ""
    redacted: bool = False
    oversized: bool = False

    @property
    def recoverable(self) -> bool:
        return bool(self.text) and not self.redacted and not self.oversized

    def to_metadata_dict(self, index: int) -> dict[str, Any]:
        """Return strictly text-free metadata for ``--list`` / response envelopes."""
        return {
            "index": int(index),
            "seq_id": int(self.seq_id),
            "ts": self.ts,
            "chars": int(self.chars),
            "mode": self.mode,
            "target_app": self.target_app,
            "delivery_status": self.delivery_status,
            "redacted": bool(self.redacted),
            "oversized": bool(self.oversized),
            "recoverable": self.recoverable,
        }


class RecentDeliveryBuffer:
    """Pure in-memory 5-slot ring buffer with whole-entry secret & 256 KiB tombstone guards."""

    def __init__(
        self,
        *,
        maxlen: int = RECENT_DELIVERY_MAXLEN,
        max_bytes: int = RECENT_DELIVERY_MAX_BYTES,
    ) -> None:
        self._maxlen: int = max(1, int(maxlen))
        self._max_bytes: int = max(1, int(max_bytes))
        self._entries: deque[RecentDeliveryEntry] = deque(maxlen=self._maxlen)

    @property
    def maxlen(self) -> int:
        return self._maxlen

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def count(self) -> int:
        return len(self._entries)

    def recoverable_count(self) -> int:
        return sum(1 for entry in self._entries if entry.recoverable)

    def get(self, index: int) -> RecentDeliveryEntry | None:
        if isinstance(index, bool) or not isinstance(index, int) or index < 1 or index > len(self._entries):
            return None
        return self._entries[index - 1]

    def list_metadata(self) -> list[dict[str, Any]]:
        return [entry.to_metadata_dict(idx) for idx, entry in enumerate(self._entries, 1)]

    def record(
        self,
        text: str,
        *,
        seq_id: int,
        ts: str = "",
        mode: str = "",
        target_app: str = "",
        delivery_status: str = "",
        redact_fn: Callable[[str], str] | None = None,
    ) -> RecentDeliveryEntry | None:
        raw = str(text or "")
        if not raw.strip():
            return None
        encoded = raw.encode("utf-8", errors="replace")
        normalized = encoded.decode("utf-8")
        eff_ts = str(ts or "").strip() or format_local_iso_ts()
        eff_mode = str(mode or "").strip()
        eff_deliv = str(delivery_status or "").strip()
        eff_redact = redact_fn if redact_fn is not None else redact_secrets

        safe_app = ""
        raw_app = " ".join(str(target_app or "").split()).strip()[:48]
        if raw_app:
            raw_app = raw_app.encode("utf-8", errors="replace").decode("utf-8")
            try:
                if eff_redact(raw_app) == raw_app:
                    safe_app = raw_app
            except Exception:
                safe_app = ""

        if len(encoded) > self._max_bytes:
            entry = RecentDeliveryEntry(
                seq_id=int(seq_id),
                ts=eff_ts,
                chars=len(normalized),
                mode=eff_mode,
                target_app=safe_app,
                delivery_status=eff_deliv,
                text="",
                redacted=False,
                oversized=True,
            )
            self._entries.appendleft(entry)
            return entry

        is_redacted = False
        try:
            if eff_redact(normalized) != normalized:
                is_redacted = True
        except Exception:
            is_redacted = True

        entry = RecentDeliveryEntry(
            seq_id=int(seq_id),
            ts=eff_ts,
            chars=len(normalized),
            mode=eff_mode,
            target_app=safe_app,
            delivery_status=eff_deliv,
            text="" if is_redacted else normalized,
            redacted=is_redacted,
            oversized=False,
        )
        self._entries.appendleft(entry)
        return entry

_SAFE_SESSION_ID_CHARS: frozenset[str] = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
_TRANSCRIPT_AGENT_RE: re.Pattern[str] = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_TRANSCRIPT_SESSION_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TRANSCRIPT_REMOTE_SESSION_ID_RE: re.Pattern[str] = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_REMOTE_WORKSPACE_SESSION_ID_RE: re.Pattern[str] = re.compile(r"^cwd-[0-9a-f]{12}$")
_SUSPICIOUS_SESSION_SECRET_RE: re.Pattern[str] = re.compile(
    r"(?:^|[._-])(?:sk[-_]|pk_|rk_|gsk_|gh[pousr]_|github_pat_|glpat-|xox[bpar]-|"
    r"aiza|akia|asia|bearer|eyj[a-z0-9_-]{5,}\.|hf_|npm_|pypi-|ya29\.)",
    re.IGNORECASE,
)
_HARD_CANCEL_REASONS: tuple[str, ...] = (
    "cancelled",
    "shutdown",
    "client_timeout",
    "client_disconnected",
)


def _resolve_effective_ui_language(
    cfg: Config,
    *,
    env: Mapping[str, str] | None = None,
    platform: Any = None,
) -> str:
    host_culture_fn = getattr(platform, "_host_ui_culture", None)
    win_culture = host_culture_fn() if callable(host_culture_fn) else None
    return resolve_ui_language(cfg.ui.language, env=env, win_ui_culture=win_culture)


def _elapsed_ms(t0: float, clock_fn: Callable[[], float] = time.monotonic) -> int:
    return max(0, int(round((clock_fn() - t0) * 1000)))


@dataclass(frozen=True)
class PipelineResult:
    ok: bool
    seq_id: int
    final_text: str = ""
    skipped_reason: str = ""
    audio_source: str = ""
    switched_fallback: bool = False
    gate: AudioGateResult | None = None
    session: SessionSnapshot | None = None
    asr: AsrResult | None = None
    refined: RefinerResult | None = None
    paste: PasteOutcome | None = None
    error: str = ""
    asr_chunks: int = 1
    asr_chunk_secs: tuple[float, ...] = ()
    asr_chunk_ms: tuple[int, ...] = ()
    asr_missed_chunks: int = 0
    asr_retries: int = 0
    asr_retry_reasons: tuple[str, ...] = ()
    saved_audio: str = ""
    gate_ms: int = 0
    sync_ms: int = 0
    refine_init_ms: int = 0
    deliver_ms: int = 0
    total_ms: int = 0
    queue_wait_ms: int = 0
    ctx_chars: int = 0
    ctx_chunks: int = 0
    mode: str = "agent"
    ctx_fallback: str = ""
    workspace_cwd: str = ""
    utterance_id: str = ""
    record_ts_iso: str = ""
    inline_hotwords_apply: InlineHotwordApplyResult | None = None


def _is_pure_inline_hotword_command(ref_res: RefinerResult | None) -> bool:
    inline_hw = ref_res.inline_hotwords if ref_res is not None else None
    return bool(inline_hw is not None and inline_hw.kind == "pure_command")


def _derive_delivery_status(res: PipelineResult, *, dry_run: bool) -> str:
    if res.ok:
        if _is_pure_inline_hotword_command(res.refined) and res.asr_missed_chunks == 0:
            return "inline_command"
        if res.paste is None:
            return "dry_run" if dry_run else "pasted"
        if res.paste.pasted:
            return "pasted"
        if res.paste.clipboard:
            return "copied"
        return "undelivered_recoverable" if res.saved_audio else "undelivered_unrecoverable"
    return "undelivered_recoverable" if res.saved_audio else "undelivered_unrecoverable"


def _sanitize_diag_session_key(
    session: SessionSnapshot | None,
    *,
    redact_fn: Callable[[str], str],
) -> str:
    """Return a privacy-safe ``session_key`` for ``status`` / ``diag.jsonl`` telemetry.

    Remote probe session IDs cross a trust boundary: allow only strict UUIDs or
    ``cwd-<12hex>`` workspace pseudo-IDs verbatim, and hash any non-standard or
    secret-like session ID to an irreversible ``sha256-<12hex>`` digest while
    leaving internal tracker/refiner cache keys untouched.
    """
    if session is None:
        return ""
    raw_key = str(getattr(session, "session_key", "") or "")
    m = getattr(session, "match", None)
    if m is None:
        return redact_fn(raw_key)
    origin = str(getattr(m, "origin", "") or "").strip().lower()
    host_name = str(getattr(m, "host_name", "") or "").strip()
    cli = str(getattr(m, "cli", "") or "").strip()
    sid = str(getattr(m, "session_id", "") or "").strip()
    is_remote = origin == "remote" or bool(host_name) or raw_key.startswith("remote:")
    if is_remote:
        safe_host = redact_fn(host_name)
        safe_cli = redact_fn(cli)
        if not sid:
            return f"remote:{safe_host}:{safe_cli}:"
        if (
            (_TRANSCRIPT_REMOTE_SESSION_ID_RE.match(sid) or _REMOTE_WORKSPACE_SESSION_ID_RE.match(sid))
            and not _SUSPICIOUS_SESSION_SECRET_RE.search(sid)
            and redact_fn(sid) == sid
        ):
            return f"remote:{safe_host}:{safe_cli}:{sid}"
        digest = hashlib.sha256(sid.encode("utf-8", errors="replace")).hexdigest()[:12]
        return f"remote:{safe_host}:{safe_cli}:sha256-{digest}"
    if sid and (_SUSPICIOUS_SESSION_SECRET_RE.search(sid) or redact_fn(raw_key) != raw_key):
        digest = hashlib.sha256(sid.encode("utf-8", errors="replace")).hexdigest()[:12]
        return f"{redact_fn(cli)}:sha256-{digest}"
    return redact_fn(raw_key)


def build_pipeline_summary(
    seq_id: int,
    res: PipelineResult,
    *,
    dry_run: bool = False,
    recorder_lost: bool = False,
    recovery_count: int = 0,
    recovery_gap_ms: int = 0,
    audio_error: str = "",
    queue_wait_ms: int | None = None,
    rec_start_ms: int | None = None,
    startup_first_byte_ms: int | None = None,
    startup_deadzone_ms: int | None = None,
    startup_nonzero_timeout: bool = False,
    startup_reopen_count: int = 0,
    redact_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Build a strictly text-free, secret-redacted numeric summary for status & diag.jsonl."""
    clean_str = redact_fn if redact_fn is not None else (lambda s: redact_secrets(s))
    in_tok = res.refined.input_tokens if res.refined else None
    cached_tok = res.refined.cached_input_tokens if res.refined else None
    out_tok = res.refined.output_tokens if res.refined else None
    rsn_tok = res.refined.reasoning_tokens if res.refined else None
    eff_q_wait = max(0, int(res.queue_wait_ms if queue_wait_ms is None else queue_wait_ms))
    summary: dict[str, Any] = {
        "id": res.utterance_id or generate_utterance_id(),
        "ts": res.record_ts_iso or format_local_iso_ts(),
        "seq_id": seq_id,
        "ok": res.ok,
        "skipped_reason": res.skipped_reason,
        "audio_source": res.audio_source,
        "mode": res.mode,
        "switched_fallback": res.switched_fallback,
        "session_key": _sanitize_diag_session_key(res.session, redact_fn=clean_str),
        "matched_by": _sanitize_matched_by(res.session),
        "asr_provider": res.asr.provider if res.asr else "",
        "asr_model": res.asr.model if res.asr else "",
        "refiner_provider": res.refined.provider if res.refined else "",
        "refiner_model": sanitize_model_display(res.refined.model, redact_fn=clean_str) if res.refined else "",
        "refiner_fallback": res.refined.used_fallback if res.refined else "",
        "pasted": res.paste.pasted if res.paste else False,
        "clipboard": res.paste.clipboard if res.paste else False,
        "paste_reason": (
            res.paste.reason
            if res.paste
            else (
                "inline_command"
                if (res.ok and _is_pure_inline_hotword_command(res.refined) and res.asr_missed_chunks == 0)
                else ("dry_run" if dry_run and res.ok else "")
            )
        ),
        "delivery_status": _derive_delivery_status(res, dry_run=dry_run),
        "raw_audio_sec": round(res.gate.duration_sec, 3) if res.gate else 0.0,
        "voiced_audio_sec": round(res.gate.voiced_sec, 3) if res.gate else 0.0,
        "queue_wait_ms": eff_q_wait,
        "gate_ms": res.gate_ms,
        "sync_ms": res.sync_ms,
        "asr_ms": res.asr.latency_ms if res.asr else 0,
        "refine_init_ms": res.refine_init_ms,
        "refine_ms": res.refined.latency_ms if res.refined else 0,
        "deliver_ms": res.deliver_ms,
        "total_ms": res.total_ms,
        "asr_chars": len(res.asr.text.strip()) if res.asr else 0,
        "final_chars": len(res.final_text),
        "ctx_chars": res.ctx_chars,
        "ctx_chunks": res.ctx_chunks,
        "ctx_fallback": res.ctx_fallback,
        "input_tokens": in_tok,
        "cached_input_tokens": cached_tok,
        "output_tokens": out_tok,
        "reasoning_tokens": rsn_tok,
    }
    if in_tok is not None and in_tok > 0 and cached_tok is not None:
        summary["cache_hit_pct"] = round(100.0 * cached_tok / in_tok, 1)
    if res.asr and res.asr.is_single_hop_refined:
        summary["is_single_hop_refined"] = True
    if res.refined and res.refined.audio_tokens is not None:
        summary["audio_tokens"] = res.refined.audio_tokens
    if res.refined and (res.refined.thought_chunks > 0 or res.refined.thought_chars > 0):
        summary["thought_chunks"] = res.refined.thought_chunks
        summary["thought_chars"] = res.refined.thought_chars
    if (
        res.asr
        and (res.asr.input_tokens is not None or res.asr.audio_tokens is not None)
        and (res.refined is None or res.refined.used_fallback != "single_hop_passthrough")
    ):
        if res.asr.input_tokens is not None:
            summary["asr_input_tokens"] = res.asr.input_tokens
            summary["asr_cached_input_tokens"] = res.asr.cached_input_tokens
            summary["asr_output_tokens"] = res.asr.output_tokens
            summary["asr_reasoning_tokens"] = res.asr.reasoning_tokens
        if res.asr.audio_tokens is not None:
            summary["asr_audio_tokens"] = res.asr.audio_tokens
    eff_asr_retries = max(
        int(res.asr.retries) if res.asr else 0,
        int(res.asr_retries or 0),
    )
    if eff_asr_retries > 0:
        summary["asr_retries"] = eff_asr_retries
    eff_asr_retry_reasons = cap_asr_retry_reasons(
        (res.asr.retry_reasons if res.asr and res.asr.retry_reasons else ())
        or (res.asr_retry_reasons or ())
    )
    if eff_asr_retry_reasons:
        summary["asr_retry_reasons"] = list(eff_asr_retry_reasons)
    if res.asr and res.asr.recitation_rescued:
        summary["recitation_rescued"] = True
    if res.asr and res.asr.duration_ms is not None:
        summary["asr_duration_ms"] = res.asr.duration_ms
    if res.asr and res.asr.request_id:
        summary["asr_request_id"] = clean_str(res.asr.request_id)
    if res.refined and res.refined.lock_wait_ms > 0:
        summary["refiner_lock_wait_ms"] = int(res.refined.lock_wait_ms)
    if res.skipped_reason in (
        "cancelled",
        "shutdown",
        "superseded",
        "empty_asr",
        "partial_asr",
        "too_short",
        "silence",
        "noise_only",
        "mic_no_stream",
    ):
        eff_fast = False
    elif res.refined is not None:
        eff_fast = (
            bool(res.refined.used_fast)
            and res.refined.used_fallback in ("", "single_hop_passthrough")
            and not res.refined.draft_backfilled
        )
    else:
        eff_fast = bool(
            res.ok
            and res.asr is not None
            and res.asr.used_fast
            and bool((res.asr.text or "").strip())
        )
    if eff_fast:
        summary["refiner_fast"] = True
    eff_sess_init_ms = (
        int(res.refined.session_init_ms)
        if res.refined is not None
        else int(res.asr.session_init_ms if res.asr is not None else 0)
    )
    if eff_sess_init_ms > 0:
        summary["refiner_session_init_ms"] = eff_sess_init_ms
    if res.refined and res.refined.retries > 0:
        summary["refiner_retries"] = res.refined.retries
    if res.refined and res.refined.warning:
        summary["refiner_warning"] = clean_str(res.refined.warning)
    if res.error:
        summary["error"] = clean_str(res.error)
    if res.asr_chunks > 1:
        summary["asr_chunks"] = res.asr_chunks
        if res.asr_chunk_secs:
            summary["asr_chunk_secs"] = list(res.asr_chunk_secs)
    eff_asr_chunk_ms = res.asr_chunk_ms or (res.asr.chunk_ms if res.asr else ())
    if eff_asr_chunk_ms:
        summary["asr_chunk_ms"] = [max(0, int(x)) for x in eff_asr_chunk_ms]
    if res.asr_missed_chunks > 0:
        summary["asr_missed_chunks"] = res.asr_missed_chunks
    if res.gate and res.gate.trimmed_sec > 0.0:
        summary["silence_trimmed_sec"] = round(res.gate.trimmed_sec, 3)
        summary["silence_trim_cuts"] = res.gate.trim_cuts
    if res.gate and res.gate.steady_noise_gated:
        summary["steady_noise_gated"] = True
    if res.saved_audio:
        summary["saved_audio"] = clean_str(res.saved_audio)
    if dry_run:
        summary["dry_run"] = True
    if recorder_lost:
        summary["capture_interrupted"] = True
    if recovery_count > 0:
        summary["recovery_count"] = recovery_count
        summary["recovery_gap_ms"] = recovery_gap_ms
    if (not res.ok or recorder_lost) and audio_error:
        summary["audio_error"] = clean_str(audio_error)
    if rec_start_ms is not None:
        summary["rec_start_ms"] = max(0, int(rec_start_ms))
    if startup_first_byte_ms is not None:
        summary["startup_first_byte_ms"] = max(0, int(startup_first_byte_ms))
    if startup_deadzone_ms is not None:
        summary["startup_deadzone_ms"] = max(0, int(startup_deadzone_ms))
    if startup_nonzero_timeout:
        summary["startup_nonzero_timeout"] = True
    if startup_reopen_count > 0:
        summary["startup_reopen_count"] = int(startup_reopen_count)
    inline_hw = res.refined.inline_hotwords if res.refined is not None else None
    if inline_hw is not None and (
        inline_hw.kind in ("pure_command", "mixed") or inline_hw.had_sentinel
    ):
        # Strictly privacy-safe enums & counts only — NEVER log terms, aliases, draft, or toast copy.
        summary["inline_hotwords_kind"] = inline_hw.kind
        summary["inline_hotwords_ops"] = len(inline_hw.ops)
        if res.inline_hotwords_apply is not None:
            summary["inline_hotwords_changed"] = bool(res.inline_hotwords_apply.changed)
            if res.inline_hotwords_apply.error:
                summary["inline_hotwords_error"] = True
        eff_hw_reasons = cap_inline_hotword_reasons(
            (
                *(inline_hw.reason_codes or ()),
                *(
                    res.inline_hotwords_apply.reason_codes
                    if res.inline_hotwords_apply is not None
                    else ()
                ),
            )
        )
        if eff_hw_reasons:
            summary["inline_hotword_reasons"] = list(eff_hw_reasons)
    return summary


def _is_safe_session_token(val: str) -> bool:
    return bool(val) and all(ch in _SAFE_SESSION_ID_CHARS for ch in val)


def _mask_session_token(raw_id: str) -> str:
    if _is_safe_session_token(raw_id):
        return raw_id[:8]
    return hashlib.sha256(raw_id.encode("utf-8", errors="replace")).hexdigest()[:8]


def _mask_session_key(snap: SessionSnapshot | None) -> str:
    if snap is None:
        return ""
    m = getattr(snap, "match", None)
    cli = str(getattr(m, "cli", "") or "").strip()
    sid = str(getattr(m, "session_id", "") or "").strip()
    if cli and sid:
        safe_cli = cli if _is_safe_session_token(cli) else "other"
        return f"{safe_cli}:{_mask_session_token(sid)}"
    raw = str(getattr(snap, "session_key", "") or "").strip()
    if not raw:
        return ""
    prefix, sep, tail = raw.rpartition(":")
    if sep:
        safe_cli = prefix if _is_safe_session_token(prefix) else "other"
        return f"{safe_cli}:{_mask_session_token(tail)}"
    return _mask_session_token(raw)


def _sanitize_matched_by(snap: SessionSnapshot | None) -> str:
    if snap is None:
        return ""
    m = getattr(snap, "match", None)
    is_remote = str(getattr(m, "origin", "") or "").strip().lower() == "remote" or bool(
        str(getattr(m, "host_name", "") or "").strip()
    )
    return sanitize_matched_by_value(getattr(m, "matched_by", ""), is_remote=is_remote)


def _workspace_basename(cwd: str) -> str:
    cleaned = (cwd or "").replace("\\", "/").strip().rstrip("/")
    if not cleaned:
        return ""
    name = Path(cleaned).name
    return "" if (not name or name.endswith(":")) else name


def _may_run_stage2_refiner(
    cfg: Config, refiner: BaseRefiner, asr_provider: BaseAsrProvider
) -> bool:
    prov = cfg.refiner.provider.strip().lower()
    if prov in ("", "off", "none", "false", "0", "disabled"):
        return False
    if getattr(refiner, "provider_name", "off") in ("", "off", "none"):
        return False
    if not cfg.refiner.force_on_single_hop and _is_single_hop_asr_provider(asr_provider):
        return False
    return True


def _will_run_stage2_refiner(cfg: Config, refiner: BaseRefiner, asr_res: AsrResult) -> bool:
    prov = cfg.refiner.provider.strip().lower()
    if prov in ("", "off", "none", "false", "0", "disabled"):
        return False
    if getattr(refiner, "provider_name", "off") in ("", "off", "none"):
        return False
    if asr_res.is_single_hop_refined and not cfg.refiner.force_on_single_hop:
        return False
    return True


def _join_chunk_texts(parts: Sequence[str]) -> str:
    out: list[str] = []
    for raw in parts:
        s = raw.strip()
        if not s:
            continue
        if not out:
            out.append(s)
            continue
        prev = out[-1]
        if prev[-1].isascii() and prev[-1].isalnum() and s[0].isascii() and s[0].isalnum():
            out.append(" " + s)
        elif prev[-1] in "，。！？；：,.!?;:\n":
            out.append(s)
        else:
            out.append("，" + s if not prev[-1].isascii() else " " + s)
    return "".join(out).strip()


def _is_remote_session_snapshot(snap: SessionSnapshot | None) -> bool:
    if snap is None:
        return False
    raw_key = str(getattr(snap, "session_key", "") or "").strip()
    m = getattr(snap, "match", None)
    origin = str(getattr(m, "origin", "") or "").strip().lower()
    host_name = str(getattr(m, "host_name", "") or "").strip()
    matched_by = str(getattr(m, "matched_by", "") or "").strip().lower()
    return (
        raw_key.startswith("remote:")
        or origin == "remote"
        or bool(host_name)
        or matched_by == "remote"
        or matched_by.startswith("remote_")
    )


def _derive_failed_label(
    snap: SessionSnapshot | None, win: ForegroundWindow, workspace_cwd: str = ""
) -> str:
    if _is_remote_session_snapshot(snap):
        m = getattr(snap, "match", None)
        seed = str(getattr(snap, "session_key", "") or "").strip() or "|".join(
            str(getattr(m, attr, "") or "").strip()
            for attr in ("host_name", "cli", "session_id", "cwd")
        )
        digest = hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()[:8]
        return f"remote-{digest}"
    for cwd_cand in ((snap.match.cwd if snap else ""), win.cwd, workspace_cwd):
        if cwd_cand and cwd_cand.strip():
            name = Path(cwd_cand.strip().rstrip("/\\")).name
            if name:
                return name
    if snap and snap.match.cli and snap.match.session_id:
        return f"{snap.match.cli}-{snap.match.session_id[:8]}"
    return ""


def _make_cancel_check(
    seq_id: int,
    is_current_seq: Callable[[int], bool] | None,
    is_cancelled: Callable[[], bool] | None,
    cancel_token: CancelToken | None = None,
) -> Callable[[], bool] | None:
    if is_current_seq is None and is_cancelled is None and cancel_token is None:
        return None

    def _check() -> bool:
        if cancel_token is not None and cancel_token.is_cancelled():
            return True
        if is_cancelled is not None and is_cancelled():
            return True
        if is_current_seq is not None and not is_current_seq(seq_id):
            return True
        return False

    return _check


def _raise_if_cancelled(
    cancel_token: CancelToken | None = None,
    *,
    cancel_check: Callable[[], bool] | None = None,
    cancel_reason_fn: Callable[[], str] | None = None,
) -> None:
    """Checkpoint cancellation and unwind linearly via ``OperationCancelled``."""
    if cancel_token is not None:
        cancel_token.checkpoint()
    if cancel_reason_fn is not None:
        if rsn := cancel_reason_fn():
            raise OperationCancelled(rsn)
    elif cancel_check is not None and cancel_check():
        if cancel_token is not None:
            cancel_token.checkpoint()
        raise OperationCancelled("superseded")


class _IsolatedSessionTrackerView:
    """Read-only tracker view optionally binding a fixed snapshot key and/or gating prior reads."""

    def __init__(
        self,
        inner: SessionTracker,
        bound_session_key: str,
        *,
        allow_prior: bool = True,
    ) -> None:
        self._inner = inner
        self._bound_session_key = bound_session_key
        self._allow_prior = bool(allow_prior)

    @property
    def has_bound_session(self) -> bool:
        return bool(self._bound_session_key)

    def _eff_key(self, session_key: str) -> str:
        return session_key or self._bound_session_key

    def get_refiner_context_with_prior(self, session_key: str, *args: Any, **kwargs: Any) -> Any:
        if not self._allow_prior:
            kwargs = {**kwargs, "allow_prior": False}
        fn = getattr(self._inner, "get_refiner_context_with_prior", None)
        if callable(fn):
            return fn(self._eff_key(session_key), *args, **kwargs)
        raw_chunks, git_ctx = self._inner.get_refiner_context(
            self._eff_key(session_key),
            **{k: v for k, v in kwargs.items() if k != "allow_prior"},
        )
        return "", raw_chunks, git_ctx

    def get_refiner_context(self, session_key: str, *args: Any, **kwargs: Any) -> Any:
        return self._inner.get_refiner_context(self._eff_key(session_key), *args, **kwargs)

    def get_state(self, session_key: str) -> Any:
        return self._inner.get_state(self._eff_key(session_key))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _is_single_hop_asr_provider(eff_asr: BaseAsrProvider) -> bool:
    """Return True when ``eff_asr`` has single-hop audio capability (independent of ``force_on_single_hop``)."""
    return bool(
        isinstance(eff_asr, (GeminiAudioProvider, ChatAudioAsrProvider))
        or getattr(eff_asr, "single_hop", False)
    )


_LOCAL_CLI_SINGLE_HOP_ASR_PROVIDERS: frozenset[str] = frozenset({"codex-cli", "agy"})


def _resolve_local_cli_single_hop_provider(
    cfg: Config,
    asr_provider: Any = None,
    *,
    resolved_asr_provider: str = "",
) -> str:
    """Return the active local CLI single-hop ASR provider (``'codex-cli'`` / ``'agy'``), or ``''``."""
    if cfg.refiner.force_on_single_hop:
        return ""
    if asr_provider is not None:
        if not bool(getattr(asr_provider, "single_hop", False)):
            return ""
        prov = str(getattr(asr_provider, "provider_name", "") or "").strip().lower()
    else:
        prov = (resolved_asr_provider or "").strip().lower()
    return prov if prov in _LOCAL_CLI_SINGLE_HOP_ASR_PROVIDERS else ""


def _is_local_cli_single_hop_asr(
    cfg: Config,
    asr_provider: Any = None,
    *,
    resolved_asr_provider: str = "",
) -> bool:
    """Return True when Stage 1 runs a local CLI native audio single-hop provider (Stage 2 uses NoopRefiner, max 1 worker)."""
    return bool(
        _resolve_local_cli_single_hop_provider(
            cfg, asr_provider, resolved_asr_provider=resolved_asr_provider
        )
    )


def _is_codex_cli_single_hop_asr(
    cfg: Config,
    asr_provider: Any = None,
    *,
    resolved_asr_provider: str = "",
) -> bool:
    """Return True when Stage 1 runs codex-cli native audio single-hop (auto/OAuth hot-reload eligible)."""
    return (
        _resolve_local_cli_single_hop_provider(
            cfg, asr_provider, resolved_asr_provider=resolved_asr_provider
        )
        == "codex-cli"
    )


def _existing_recoverable_retry_audio(
    raw_wav: bytes | str | Path,
    runtime_dir: Path | None,
) -> str:
    """Return the existing unexpired ``failed/`` WAV path for ``audio_source == 'retry'`` without duplicating it."""
    if runtime_dir is None or not isinstance(raw_wav, (str, Path)):
        return ""
    raw_str = str(raw_wav).strip()
    if not raw_str:
        return ""
    cand = Path(raw_str).expanduser()
    fdir = get_failed_audio_dir(runtime_dir, create=False)
    try:
        if not cand.is_file() or cand.is_symlink():
            return ""
        cand.resolve().relative_to(fdir.resolve())
        st_f = cand.stat()
        if st_f.st_size <= 0:
            return ""
        if FAILED_AUDIO_MAX_AGE_SEC > 0 and (time.time() - st_f.st_mtime) > FAILED_AUDIO_MAX_AGE_SEC:
            return ""
        return str(cand)
    except (OSError, ValueError):
        return ""


def _normalized_chunk_floor_dbfs(floor_dbfs: float, gain_db: float) -> float:
    """Map raw ``floor_dbfs`` into post-normalization scale using ``gate.gain_db``."""
    base = float(floor_dbfs)
    if not math.isfinite(gain_db) or gain_db == 0.0:
        return base
    shifted = base + float(gain_db)
    return min(-3.0, shifted) if gain_db > 0.0 else shifted


def _transcribe_wav_chunks(
    wav_bytes: bytes,
    *,
    eff_asr: BaseAsrProvider,
    asr_ctx: Any,
    floor_dbfs: float,
    audio_cfg: AudioConfig | None = None,
    gain_db: float = 0.0,
    max_chunk_sec: float | None = None,
    seq_id: int = 1,
    is_current_seq: Callable[[int], bool] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
    state_out: _Stage1State | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    _override_max_chunk_sec: float | None = None,
    _rechunked: bool = False,
    _overall_start_mono: float | None = None,
) -> tuple[AsrResult, int, tuple[float, ...]]:
    cancel_check = _make_cancel_check(seq_id, is_current_seq, is_cancelled, cancel_token)
    prov_chunk_sec = getattr(eff_asr, "max_chunk_sec", None)
    prov_cap = (
        float(prov_chunk_sec)
        if prov_chunk_sec is not None and float(prov_chunk_sec) > 0
        else None
    )
    if _override_max_chunk_sec is not None:
        eff_max_chunk_sec = float(_override_max_chunk_sec)
    elif max_chunk_sec is None:
        if prov_cap is not None:
            eff_max_chunk_sec = prov_cap
        else:
            eff_max_chunk_sec = (
                SINGLE_HOP_MAX_CHUNK_SEC
                if _is_single_hop_asr_provider(eff_asr)
                else DEFAULT_MAX_CHUNK_SEC
            )
    else:
        explicit_cap = float(max_chunk_sec)
        eff_max_chunk_sec = (
            min(explicit_cap, prov_cap) if prov_cap is not None else explicit_cap
        )
    norm_floor_dbfs = _normalized_chunk_floor_dbfs(floor_dbfs, gain_db)
    t_overall = _overall_start_mono if _overall_start_mono is not None else clock_fn()
    infos = inspect_wav_chunks(wav_bytes, max_chunk_sec=eff_max_chunk_sec, floor_dbfs=norm_floor_dbfs)
    if len(infos) <= 1:
        _raise_if_cancelled(cancel_token, cancel_check=cancel_check)
        t_single0 = clock_fn()
        try:
            single_res = eff_asr.transcribe(
                wav_bytes, context=asr_ctx, is_cancelled=cancel_check, cancel_token=cancel_token
            )
        except OperationCancelled as single_cancel:
            single_chunk_ms = (max(0, int(round((clock_fn() - t_single0) * 1000))),)
            single_retries = max(0, int(getattr(single_cancel, "retries_used", 0) or 0))
            single_reasons = cap_asr_retry_reasons(getattr(single_cancel, "retry_reasons", ()))
            if state_out is not None:
                state_out.asr_chunk_ms = single_chunk_ms
                if single_retries > 0:
                    state_out.asr_retries = max(int(state_out.asr_retries or 0), single_retries)
                if single_reasons:
                    state_out.asr_retry_reasons = single_reasons
            if not getattr(single_cancel, "_asr_chunk_ms", ()):
                setattr(single_cancel, "_asr_chunk_ms", single_chunk_ms)
            raise
        except Exception as single_exc:
            if (
                isinstance(single_exc, AsrRechunkRequiredError)
                and not _rechunked
                and 0.0 < single_exc.max_chunk_sec < eff_max_chunk_sec
            ):
                return _transcribe_wav_chunks(
                    wav_bytes,
                    eff_asr=eff_asr,
                    asr_ctx=asr_ctx,
                    floor_dbfs=floor_dbfs,
                    audio_cfg=audio_cfg,
                    gain_db=gain_db,
                    max_chunk_sec=max_chunk_sec,
                    seq_id=seq_id,
                    is_current_seq=is_current_seq,
                    is_cancelled=is_cancelled,
                    cancel_token=cancel_token,
                    state_out=state_out,
                    clock_fn=clock_fn,
                    _override_max_chunk_sec=single_exc.max_chunk_sec,
                    _rechunked=True,
                    _overall_start_mono=t_overall,
                )
            single_chunk_ms = (max(0, int(round((clock_fn() - t_single0) * 1000))),)
            single_retries = max(0, int(getattr(single_exc, "retries_used", 0) or 0))
            single_reasons = cap_asr_retry_reasons(getattr(single_exc, "retry_reasons", ()))
            if state_out is not None:
                state_out.asr_chunks = 1
                state_out.asr_chunk_secs = ()
                state_out.asr_chunk_ms = single_chunk_ms
                state_out.asr_retries = single_retries
                state_out.asr_retry_reasons = single_reasons
            try:
                setattr(single_exc, "_asr_chunks", 1)
                setattr(single_exc, "_asr_chunk_secs", ())
                setattr(single_exc, "_asr_chunk_ms", single_chunk_ms)
                setattr(single_exc, "_asr_retries", single_retries)
                if single_reasons:
                    setattr(single_exc, "_asr_retry_reasons", single_reasons)
            except Exception:
                pass
            raise
        now_single = clock_fn()
        single_chunk_ms = (max(0, int(round((now_single - t_single0) * 1000))),)
        if state_out is not None:
            state_out.asr_chunk_ms = single_chunk_ms
        if isinstance(single_res, AsrResult):
            if _overall_start_mono is not None:
                single_res = replace(
                    single_res,
                    latency_ms=max(0, int(round((now_single - _overall_start_mono) * 1000))),
                    chunk_ms=single_chunk_ms,
                )
            else:
                single_res = replace(single_res, chunk_ms=single_chunk_ms)
        return single_res, 1, ()

    active_infos: list[Any] = list(infos)
    chunk_rechunked: list[bool] = [_rechunked] * len(active_infos)
    chunk_secs = tuple(round(c.duration_sec, 2) for c in active_infos)
    if state_out is not None:
        state_out.asr_chunks = len(active_infos)
        state_out.asr_chunk_secs = chunk_secs
    t0 = t_overall
    results: list[AsrResult | None] = [None] * len(active_infos)
    chunk_ms: list[int | None] = [None] * len(active_infos)
    chunk_started_at: list[float | None] = [None] * len(active_infos)
    chunk_retries: list[int] = [0] * len(active_infos)
    chunk_retry_reasons: list[tuple[str, ...]] = [()] * len(active_infos)
    first_exc_lock = threading.Lock()
    first_exc: list[BaseException] = []

    def _snapshot_chunk_ms() -> tuple[int, ...]:
        now = clock_fn()
        with first_exc_lock:
            out_ms: list[int] = []
            for ms, started in zip(chunk_ms, chunk_started_at):
                if ms is not None:
                    out_ms.append(ms)
                elif started is not None:
                    out_ms.append(max(0, int(round((now - started) * 1000))))
            return tuple(out_ms)
    drop_fn = getattr(eff_asr, "drop_audio_thread", None)
    has_drop_fn = callable(drop_fn)
    asr_env = getattr(eff_asr, "env", None) if has_drop_fn else None
    asr_cfg = getattr(eff_asr, "cfg", None) if has_drop_fn else None
    asr_creds = getattr(eff_asr, "creds", None) if has_drop_fn else None
    extra_sec = (
        tuple(asr_creds.all_secret_values())
        if has_drop_fn and asr_creds is not None
        else ()
    )
    secret_drop_floor = 0

    def _check_cumulative_secret() -> None:
        nonlocal secret_drop_floor
        if not has_drop_fn:
            return
        with first_exc_lock:
            start = secret_drop_floor
            slice_texts = [
                r.text for r in results[start:] if r is not None and r.text.strip()
            ]
            next_floor = start
            while next_floor < len(results) and results[next_floor] is not None:
                next_floor += 1
        if not slice_texts:
            return
        merged_so_far = _join_chunk_texts(slice_texts)
        if (
            merged_so_far
            and redact_secrets(merged_so_far, asr_env, cfg=asr_cfg, extra_secrets=extra_sec)
            != merged_so_far
        ):
            with first_exc_lock:
                secret_drop_floor = max(secret_drop_floor, next_floor)
            try:
                drop_fn(asr_ctx)
            except Exception:
                pass

    def _outer_cancelled() -> bool:
        return cancel_check is not None and cancel_check()

    _raise_if_cancelled(cancel_token, cancel_check=cancel_check)
    tok_cm = (
        cancel_token.child()
        if cancel_token is not None
        else contextlib.nullcontext(CancelToken())
    )
    with tok_cm as batch_tok:

        def _chunk_cancelled() -> bool:
            return batch_tok.is_cancelled() or _outer_cancelled()

        def _can_rechunk_chunk(idx: int, exc: BaseException) -> bool:
            return (
                isinstance(exc, AsrRechunkRequiredError)
                and not chunk_rechunked[idx]
                and 0.0 < exc.max_chunk_sec < min(eff_max_chunk_sec, active_infos[idx].duration_sec)
            )

        def _abort_outer_pending(
            pending_futs: set[concurrent.futures.Future[AsrResult | None]],
        ) -> set[concurrent.futures.Future[AsrResult | None]]:
            outer_reason = (
                cancel_token.reason
                if (cancel_token is not None and cancel_token.is_cancelled())
                else "cancelled"
            )
            batch_tok.cancel(outer_reason)
            for f in pending_futs:
                f.cancel()
            if pending_futs:
                _, pending_futs = concurrent.futures.wait(
                    pending_futs,
                    timeout=ASR_CHUNK_ABORT_GRACE_SEC,
                    return_when=concurrent.futures.ALL_COMPLETED,
                )
            return pending_futs

        def _work(idx: int, chunk_wav: bytes, allow_rechunk: bool = False) -> AsrResult | None:
            if _chunk_cancelled():
                return None
            t_chunk0 = clock_fn()
            with first_exc_lock:
                chunk_started_at[idx] = t_chunk0
            try:
                try:
                    res = eff_asr.transcribe(
                        chunk_wav,
                        context=asr_ctx,
                        is_cancelled=_chunk_cancelled,
                        cancel_token=batch_tok,
                    )
                finally:
                    elapsed = max(0, int(round((clock_fn() - t_chunk0) * 1000)))
                    with first_exc_lock:
                        chunk_ms[idx] = elapsed
                r_used = max(0, int(getattr(res, "retries", 0) or 0))
                r_reasons = cap_asr_retry_reasons(getattr(res, "retry_reasons", ()))
                if r_used > 0 or r_reasons:
                    with first_exc_lock:
                        if r_used > chunk_retries[idx]:
                            chunk_retries[idx] = r_used
                        if r_reasons:
                            chunk_retry_reasons[idx] = r_reasons
                with first_exc_lock:
                    results[idx] = res
                _check_cumulative_secret()
                return res
            except OperationCancelled as cancel_exc:
                r_used = max(0, int(getattr(cancel_exc, "retries_used", 0) or 0))
                r_reasons = cap_asr_retry_reasons(getattr(cancel_exc, "retry_reasons", ()))
                if r_used > 0 or r_reasons:
                    with first_exc_lock:
                        if r_used > chunk_retries[idx]:
                            chunk_retries[idx] = r_used
                        if r_reasons:
                            chunk_retry_reasons[idx] = r_reasons
                return None
            except Exception as exc:
                if allow_rechunk and _can_rechunk_chunk(idx, exc):
                    raise
                r_used = max(0, int(getattr(exc, "retries_used", 0) or 0))
                r_reasons = cap_asr_retry_reasons(getattr(exc, "retry_reasons", ()))
                is_cancel_asr_err = isinstance(exc, AsrError) and "cancelled" in str(exc).lower()
                if is_cancel_asr_err and (_outer_cancelled() or batch_tok.is_cancelled()):
                    if r_used > 0 or r_reasons:
                        with first_exc_lock:
                            if r_used > chunk_retries[idx]:
                                chunk_retries[idx] = r_used
                            if r_reasons:
                                chunk_retry_reasons[idx] = r_reasons
                    return None
                should_cancel = False
                with first_exc_lock:
                    if r_used > chunk_retries[idx]:
                        chunk_retries[idx] = r_used
                    if r_reasons:
                        chunk_retry_reasons[idx] = r_reasons
                    if not first_exc:
                        first_exc.append(exc)
                        should_cancel = True
                if should_cancel:
                    batch_tok.cancel("sibling_failed")
                raise

        prov_conc = getattr(eff_asr, "max_chunk_concurrency", None)
        eff_concurrency = (
            min(MAX_ASR_CHUNK_CONCURRENCY, prov_conc)
            if isinstance(prov_conc, int) and not isinstance(prov_conc, bool) and prov_conc > 0
            else MAX_ASR_CHUNK_CONCURRENCY
        )
        max_workers = min(eff_concurrency, len(active_infos))
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        all_done = False
        outer_aborted = False
        final_chunk_ms: tuple[int, ...] | None = None
        try:
            futs: list[concurrent.futures.Future[AsrResult | None]] = []
            pending: set[concurrent.futures.Future[AsrResult | None]] = set()
            failed_exc: BaseException | None = None
            if max_workers == 1:
                idx = 0
                while idx < len(active_infos):
                    if _outer_cancelled():
                        outer_aborted = True
                        pending = _abort_outer_pending(pending)
                        break
                    fut = pool.submit(_work, idx, active_infos[idx].wav_bytes, True)
                    pending = {fut}
                    rechunk_exc: AsrRechunkRequiredError | None = None
                    while pending:
                        done, pending = concurrent.futures.wait(
                            pending,
                            timeout=0.05 if cancel_check is not None else None,
                            return_when=concurrent.futures.FIRST_EXCEPTION,
                        )
                        if done:
                            exc = fut.exception()
                            if exc is not None:
                                if _can_rechunk_chunk(idx, exc):
                                    assert isinstance(exc, AsrRechunkRequiredError)
                                    rechunk_exc = exc
                                else:
                                    failed_exc = exc
                            break
                        if _outer_cancelled():
                            outer_aborted = True
                            pending = _abort_outer_pending(pending)
                            break
                    if outer_aborted:
                        break
                    if rechunk_exc is not None:
                        if _outer_cancelled():
                            outer_aborted = True
                            pending = _abort_outer_pending(pending)
                            break
                        sub_infos = inspect_wav_chunks(
                            active_infos[idx].wav_bytes,
                            max_chunk_sec=rechunk_exc.max_chunk_sec,
                            floor_dbfs=norm_floor_dbfs,
                        )
                        if len(sub_infos) > 1:
                            n_sub = len(sub_infos)
                            active_infos[idx : idx + 1] = sub_infos
                            chunk_rechunked[idx : idx + 1] = [True] * n_sub
                            chunk_secs = tuple(round(c.duration_sec, 2) for c in active_infos)
                            with first_exc_lock:
                                results[idx : idx + 1] = [None] * n_sub
                                chunk_ms[idx : idx + 1] = [None] * n_sub
                                chunk_started_at[idx : idx + 1] = [None] * n_sub
                                chunk_retries[idx : idx + 1] = [0] * n_sub
                                chunk_retry_reasons[idx : idx + 1] = [()] * n_sub
                            if state_out is not None:
                                state_out.asr_chunks = len(active_infos)
                                state_out.asr_chunk_secs = chunk_secs
                            continue
                        failed_exc = rechunk_exc
                    if failed_exc is not None:
                        break
                    results[idx] = fut.result()
                    idx += 1
            else:
                futs = [pool.submit(_work, idx, c.wav_bytes) for idx, c in enumerate(active_infos)]
                pending = set(futs)
                while pending:
                    done, pending = concurrent.futures.wait(
                        pending,
                        timeout=0.05 if cancel_check is not None else None,
                        return_when=concurrent.futures.FIRST_EXCEPTION,
                    )
                    for fut in done:
                        if fut.cancelled():
                            continue
                        exc = fut.exception()
                        if exc is not None:
                            failed_exc = exc
                            break
                    if failed_exc is not None:
                        break
                    if _outer_cancelled():
                        outer_aborted = True
                        pending = _abort_outer_pending(pending)
                        break

            if failed_exc is not None:
                with first_exc_lock:
                    err = first_exc[0] if first_exc else failed_exc
                batch_tok.cancel("sibling_failed")
                for f in pending:
                    f.cancel()
                if pending:
                    _, pending = concurrent.futures.wait(
                        pending,
                        timeout=ASR_CHUNK_ABORT_GRACE_SEC,
                        return_when=concurrent.futures.ALL_COMPLETED,
                    )
                all_done = not pending
                with first_exc_lock:
                    total_fail_retries = sum(chunk_retries)
                    merged_fail_reasons = cap_asr_retry_reasons(
                        [tag for group in chunk_retry_reasons for tag in group]
                    )
                final_chunk_ms = _snapshot_chunk_ms()
                try:
                    setattr(err, "_asr_chunks", len(active_infos))
                    setattr(err, "_asr_chunk_secs", chunk_secs)
                    if final_chunk_ms:
                        setattr(err, "_asr_chunk_ms", final_chunk_ms)
                    setattr(err, "_asr_retries", total_fail_retries)
                    if merged_fail_reasons:
                        setattr(err, "_asr_retry_reasons", merged_fail_reasons)
                except Exception:
                    pass
                raise err

            all_done = not pending
            if not outer_aborted and max_workers > 1:
                for idx, fut in enumerate(futs):
                    if fut.done() and not fut.cancelled() and fut.exception() is None:
                        results[idx] = fut.result()
        finally:
            with first_exc_lock:
                total_chunk_retries = sum(chunk_retries)
                merged_chunk_reasons = cap_asr_retry_reasons(
                    [tag for group in chunk_retry_reasons for tag in group]
                )
            if final_chunk_ms is None:
                final_chunk_ms = _snapshot_chunk_ms()
            if state_out is not None:
                state_out.asr_chunks = len(active_infos)
                state_out.asr_chunk_secs = chunk_secs
                state_out.asr_chunk_ms = final_chunk_ms
                state_out.asr_retries = max(int(state_out.asr_retries or 0), total_chunk_retries)
                if merged_chunk_reasons:
                    state_out.asr_retry_reasons = merged_chunk_reasons
            pool.shutdown(wait=all_done, cancel_futures=True)
            _check_cumulative_secret()

    try:
        _raise_if_cancelled(cancel_token, cancel_check=cancel_check)
    except OperationCancelled as cancel_exc:
        with first_exc_lock:
            total_cancel_retries = sum(chunk_retries)
            merged_cancel_reasons = cap_asr_retry_reasons(
                [tag for group in chunk_retry_reasons for tag in group]
            )
        if total_cancel_retries > 0:
            cancel_exc.retries_used = max(
                total_cancel_retries,
                int(getattr(cancel_exc, "retries_used", 0) or 0),
            )
        if merged_cancel_reasons:
            cancel_exc.retry_reasons = merged_cancel_reasons
        if final_chunk_ms and not getattr(cancel_exc, "_asr_chunk_ms", ()):
            setattr(cancel_exc, "_asr_chunk_ms", final_chunk_ms)
        raise

    def _sum_opt(vals: Sequence[int | None]) -> int | None:
        present = [v for v in vals if v is not None]
        return sum(present) if present else None

    non_null = [r for r in results if r is not None]
    merged_text = _join_chunk_texts([r.text for r in non_null if r.text.strip()])
    missed_chunks = 0
    eff_audio_cfg = audio_cfg if audio_cfg is not None else AudioConfig(floor_dbfs=floor_dbfs)
    chunk_min_dur = min(eff_audio_cfg.min_duration_sec, eff_audio_cfg.min_voiced_sec)
    for idx, res_i in enumerate(results):
        if res_i is None or res_i.text.strip():
            continue
        try:
            if process_wav(
                active_infos[idx].wav_bytes,
                eff_audio_cfg,
                floor_dbfs=norm_floor_dbfs,
                min_duration_sec=chunk_min_dur,
                silence_trim="off",
            ).passed:
                missed_chunks += 1
        except Exception:
            pass
    elapsed_ms = max(0, int(round((clock_fn() - t0) * 1000)))
    first = non_null[0] if non_null else None
    prov = first.provider if first else getattr(eff_asr, "provider_name", "")
    model = first.model if first else ""
    single_hop = bool(non_null) and all(r.is_single_hop_refined for r in non_null)
    total_retries = sum(r.retries for r in non_null)
    merged_retry_reasons = cap_asr_retry_reasons(
        [tag for r in non_null for tag in r.retry_reasons]
    )
    return (
        AsrResult(
            text=merged_text,
            provider=prov,
            model=model,
            latency_ms=elapsed_ms,
            is_single_hop_refined=single_hop,
            retries=total_retries,
            input_tokens=_sum_opt([r.input_tokens for r in non_null]),
            cached_input_tokens=_sum_opt([r.cached_input_tokens for r in non_null]),
            output_tokens=_sum_opt([r.output_tokens for r in non_null]),
            reasoning_tokens=_sum_opt([r.reasoning_tokens for r in non_null]),
            context_chars=max((r.context_chars for r in non_null), default=0),
            context_chunks=max((r.context_chunks for r in non_null), default=0),
            audio_tokens=_sum_opt([r.audio_tokens for r in non_null]),
            missed_chunks=missed_chunks,
            request_id=",".join(r.request_id for r in non_null if r.request_id),
            duration_ms=_sum_opt([r.duration_ms for r in non_null]),
            recitation_rescued=any(r.recitation_rescued for r in non_null),
            retry_reasons=merged_retry_reasons,
            init_ms=sum(max(0, int(r.init_ms)) for r in non_null),
            lock_wait_ms=sum(max(0, int(r.lock_wait_ms)) for r in non_null),
            used_prior_session=any(bool(r.used_prior_session) for r in non_null),
            thought_chunks=sum(max(0, int(r.thought_chunks)) for r in non_null),
            thought_chars=sum(max(0, int(r.thought_chars)) for r in non_null),
            chunk_ms=final_chunk_ms,
            used_fast=bool(non_null) and all(r.used_fast for r in non_null),
            session_init_ms=sum(max(0, int(r.session_init_ms)) for r in non_null),
        ),
        len(active_infos),
        chunk_secs,
    )


def _classify_window_for_platform(win: ForegroundWindow, platform: Any) -> str:
    if not (win.process or win.bundle_id):
        return "general_gui"
    checker = getattr(platform, "is_allowed_terminal", None)
    is_term = (lambda w: bool(checker(w))) if checker is not None else is_terminal_window
    return classify_window_category(win, is_terminal=is_term)


def _is_wayland_unverified_window(
    win: ForegroundWindow,
    *,
    platform: Any,
    window_title_override: str | None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True on native Linux Wayland when no foreground window or explicit tmux evidence exists."""
    sess = getattr(platform, "session", None)
    is_wayland = getattr(sess, "kind", "") == "wayland"
    if not is_wayland and platform is None and env is not None:
        if sys.platform == "linux" and not _effective_is_wsl(env=env):
            from .linux_env import detect_linux_session

            det = detect_linux_session(env)
            has_wl_signal = bool((env.get("WAYLAND_DISPLAY") or "").strip()) or (
                (env.get("XDG_SESSION_TYPE") or "").strip().lower() == "wayland"
            )
            is_wayland = det.kind == "wayland" or (
                has_wl_signal and det.kind in ("inconsistent", "headless")
            )
    if not is_wayland:
        return False
    has_evidence = (
        bool((window_title_override or "").strip())
        or bool(
            win.tmux_pane
            or win.process
            or win.bundle_id
            or win.tty
            or win.cwd
            or win.surface_id
            or parse_window_title_hint(win.title) is not None
        )
    )
    return not has_evidence


def _resolve_pipeline_window_routing(
    win: ForegroundWindow,
    *,
    platform: Any,
    origin_window: ForegroundWindow | None,
    window_title_override: str | None,
    audio_source: str,
    explicit_mode: str,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Return ``(should_sync_session, refiner_mode)`` for ``run_pipeline_once``."""
    # Wayland fail-closed guard: never probe background tmux/sessions/workspace hotwords when
    # running on native Linux Wayland without foreground identity or explicit tmux evidence
    # (including explicit mode="agent", once --file --dry-run, and retry --dry-run invocations).
    if _is_wayland_unverified_window(
        win, platform=platform, window_title_override=window_title_override, env=env
    ):
        return False, "general"
    m = (explicit_mode or "auto").strip().lower()
    if m == "general":
        return False, "general"
    if window_title_override is None and is_grokbot_desktop_window(win):
        # Dedicated Grok Bot desktop route: never enter terminal sync_session, background tmux,
        # remote prefetch, or IDE workspace_cwd fallback (even under explicit mode="agent" or
        # polluted cwd/tty metadata). Stage 1 dynamically elevates to "agent" only when the
        # selected replica contains valid conversation turns.
        return False, "general"
    # Shared-process X11 terminal (e.g. gnome-terminal-server with multiple tabs) or truncated
    # /proc scan could not uniquely converge TTY: never fall back to background tmux scanning
    # unless an explicit session-hook title fingerprint, tmux pane, or --title override exists.
    if (
        win.tty_ambiguous
        and window_title_override is None
        and not win.tmux_pane
        and not win.tty
        and parse_window_title_hint(win.title) is None
    ):
        return False, ("agent" if m == "agent" else "general")
    if m == "agent":
        return True, "agent"
    if window_title_override is not None or bool(
        win.tty or win.cwd or win.tmux_pane or win.surface_id
    ):
        return True, "agent"
    if not (win.process or win.bundle_id):
        if (
            parse_window_title_hint(win.title) is not None
            or audio_source in ("file", "selftest_wav", "retry")
            or (platform is None and origin_window is None)
        ):
            return True, "agent"
        return False, "general"
    cat = _classify_window_for_platform(win, platform)
    if cat == "terminal":
        return True, "agent"
    if cat == "coding_gui":
        # v0.8-3: MUST skip sync_session so WSL2 /proc or macOS fallback never injects an
        # unrelated background CLI repo's 200K session into VS Code / Cursor / Antigravity IDE!
        return False, "agent"
    return False, "general"


@dataclass(slots=True)
class _Stage1State:
    t_total0: float
    queue_wait_ms: int = 0
    gate: AudioGateResult | None = None
    gate_ms: int = 0
    switched_fallback: bool = False
    win: ForegroundWindow = field(default_factory=ForegroundWindow)
    window_category: str = "general_gui"
    should_sync: bool = False
    eff_mode: str = "agent"
    snap: SessionSnapshot | None = None
    workspace_cwd: str = ""
    vocabulary_hints: str = ""
    stage2_overflow_entries: tuple[HotwordEntry, ...] = ()
    tail_vocabulary: str = ""
    unbound_prior_chunk: str = ""
    remote_vetoed: bool = False
    asr_ctx_dialog: str = ""
    sync_ms: int = 0
    prep_ms: int = 0
    asr_res: AsrResult | None = None
    asr_chunks: int = 1
    asr_chunk_secs: tuple[float, ...] = ()
    asr_chunk_ms: tuple[int, ...] = ()
    asr_missed_chunks: int = 0
    asr_retries: int = 0
    asr_retry_reasons: tuple[str, ...] = ()
    skipped_reason: str = ""
    ctx_fallback: str = ""
    codex_promoted_sid: str = ""
    claude_promoted_sid: str = ""
    claude_promoted_route_id: str = ""
    agy_bound_sid: str = ""
    grokbot_bound_sid: str = ""
    grokbot_bound_account: str = ""
    grokbot_guard_unselected: bool = False
    utterance_id: str = ""
    record_ts: float = 0.0
    record_ts_iso: str = ""
    ref_res: RefinerResult | None = None
    deliver_ms: int = 0
    inline_hotwords_apply: InlineHotwordApplyResult | None = None
    used_clipboard_paste: bool = False
    recent_delivery_recoverable: bool = False


def _make_desktop_same_window_verifier(
    st: _Stage1State,
    *,
    tracker: SessionTracker,
    env: Mapping[str, str],
) -> Callable[[ForegroundWindow], bool] | None:
    """Return a same-window conversation verifier for Codex, Claude, AGY 2.0, or Grok Bot desktop deliveries."""
    orig_win = st.win
    codex_sid = st.codex_promoted_sid
    claude_sid = st.claude_promoted_sid
    claude_route_id = st.claude_promoted_route_id
    agy_sid = st.agy_bound_sid
    grokbot_sid = st.grokbot_bound_sid
    grokbot_account = st.grokbot_bound_account
    grokbot_unselected = bool(st.grokbot_guard_unselected)
    if (
        not codex_sid
        and not claude_sid
        and not agy_sid
        and not grokbot_sid
        and not grokbot_unselected
    ) or orig_win.origin_drifted:
        return None
    if codex_sid:
        kind = "codex"
        bound_sid = codex_sid
    elif claude_sid:
        kind = "claude"
        bound_sid = claude_sid
    elif agy_sid:
        kind = "agy"
        bound_sid = agy_sid
    elif grokbot_sid:
        kind = "grokbot"
        bound_sid = grokbot_sid
    else:
        kind = "grokbot_unselected"
        bound_sid = ""
    orig_title = (orig_win.title or "").strip()
    orig_bundle = (orig_win.bundle_id or "").strip().lower()

    def _verify(cur_win: ForegroundWindow, *, deadline: float | None = None) -> bool:
        if deadline is not None and time.monotonic() >= deadline:
            return False
        if cur_win is None or (
            not cur_win.hwnd
            and not (cur_win.process or "").strip()
            and not (cur_win.bundle_id or "").strip()
        ):
            return False
        same_window = (
            (orig_win.hwnd > 0 and cur_win.hwnd == orig_win.hwnd)
            or (orig_win.hwnd <= 0 and cur_win.hwnd <= 0)
        )
        same_desktop_proc = bool(
            orig_win.hwnd > 0
            and normalize_app_token(cur_win.process)
            and normalize_app_token(cur_win.process) == normalize_app_token(orig_win.process)
        )
        same_desktop_bundle = bool(
            orig_win.hwnd > 0
            and orig_bundle
            and (cur_win.bundle_id or "").strip().lower() == orig_bundle
        )
        if kind == "codex":
            is_target_app = is_codex_desktop_window(cur_win)
        elif kind == "claude":
            is_target_app = is_claude_desktop_window(cur_win)
        elif kind == "agy":
            is_target_app = is_antigravity_ide_window(cur_win)
        else:
            is_target_app = is_grokbot_desktop_window(cur_win)
        if not same_window or not (is_target_app or same_desktop_proc or same_desktop_bundle):
            return True
        cur_title = (cur_win.title or "").strip()
        if kind == "claude":
            cur_page_url = (getattr(cur_win, "page_url", "") or "").strip()
            if claude_route_id:
                cur_rk, cur_rsid = _parse_claude_desktop_page_url(cur_page_url)
                if cur_rk not in ("code", "cowork") or not cur_rsid:
                    return False
                if f"{cur_rk}:{cur_rsid.lower()}" != claude_route_id:
                    return False
            if deadline is not None:
                re_match = resolve_claude_desktop_session_by_title(
                    cur_title,
                    page_url=cur_page_url,
                    home=tracker.home,
                    env=env,
                    deadline=deadline,
                )
            else:
                re_match = resolve_claude_desktop_session_by_title(
                    cur_title, page_url=cur_page_url, home=tracker.home, env=env
                )
            if deadline is not None and time.monotonic() >= deadline:
                return False
            return bool(re_match is not None and re_match.session_id == bound_sid)
        if kind in ("grokbot", "grokbot_unselected"):
            if getattr(read_grokbot_selection, "_supports_raise_on_error", False) is True:
                cur_sel = read_grokbot_selection(
                    home=tracker.home, env=env, deadline=deadline, raise_on_error=True
                )
            else:
                cur_sel = read_grokbot_selection(
                    home=tracker.home, env=env, deadline=deadline
                )
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if kind == "grokbot_unselected":
                return cur_sel is None
            if cur_sel is None:
                return False
            if grokbot_account and cur_sel.account_encoded != grokbot_account:
                return False
            return cur_sel.agent_id.lower() == bound_sid.lower()
        if cur_title == orig_title:
            return True
        if kind == "codex":
            if deadline is not None:
                re_match = resolve_codex_desktop_session_by_title(
                    cur_title, home=tracker.home, env=env, deadline=deadline
                )
            else:
                re_match = resolve_codex_desktop_session_by_title(
                    cur_title, home=tracker.home, env=env
                )
        else:
            if deadline is not None:
                re_match = resolve_antigravity_ide_session_by_title(
                    cur_title, home=tracker.home, env=env, deadline=deadline
                )
            else:
                re_match = resolve_antigravity_ide_session_by_title(
                    cur_title, home=tracker.home, env=env
                )
        if deadline is not None and time.monotonic() >= deadline:
            return False
        return bool(re_match is not None and re_match.session_id == bound_sid)

    setattr(_verify, "_accepts_deadline", True)
    if kind == "grokbot" and bound_sid and grokbot_account:
        setattr(
            _verify,
            "_deferred_session_anchor",
            ("grokbot", _account_scope_digest(grokbot_account), bound_sid.lower()),
        )
    return _verify


_make_codex_desktop_same_window_verifier = _make_desktop_same_window_verifier


def _apply_fallback_same_window_verifier(
    orig_win: ForegroundWindow,
    *,
    platform: Any,
    verifier: Callable[[ForegroundWindow], bool],
) -> ForegroundWindow:
    get_fg = getattr(platform, "get_foreground_window", None)
    if not callable(get_fg):
        return replace(orig_win, origin_drifted=True)
    try:
        cur_win = get_fg()
        ok = bool(verifier(cur_win))
    except Exception:
        ok = False
    return orig_win if ok else replace(orig_win, origin_drifted=True)


def _make_pipeline_result(
    seq_id: int,
    audio_source: str,
    st: _Stage1State,
    *,
    ok: bool = False,
    final_text: str = "",
    skipped_reason: str = "",
    refined: RefinerResult | None = None,
    paste: PasteOutcome | None = None,
    deliver_ms: int = 0,
    saved_audio: str = "",
    error: str = "",
    inline_hotwords_apply: InlineHotwordApplyResult | None = None,
) -> PipelineResult:
    eff_ctx_fb = ""
    if st.eff_mode != "general":
        if (
            (refined is not None and getattr(refined, "used_prior_session", False))
            or (st.asr_res is not None and getattr(st.asr_res, "used_prior_session", False))
            or st.ctx_fallback == "prior_session"
        ):
            eff_ctx_fb = "prior_session"
        elif st.ctx_fallback == "prior_hotwords":
            eff_ctx_fb = "prior_hotwords"
    return PipelineResult(
        ok,
        seq_id,
        final_text=final_text,
        skipped_reason=skipped_reason,
        audio_source=audio_source,
        switched_fallback=st.switched_fallback,
        gate=st.gate,
        session=st.snap,
        asr=st.asr_res,
        refined=refined,
        paste=paste,
        error=error,
        asr_chunks=st.asr_chunks,
        asr_chunk_secs=st.asr_chunk_secs,
        asr_chunk_ms=st.asr_chunk_ms,
        asr_missed_chunks=st.asr_missed_chunks,
        asr_retries=max(
            int(st.asr_retries or 0),
            int(st.asr_res.retries) if st.asr_res else 0,
        ),
        asr_retry_reasons=cap_asr_retry_reasons(
            (st.asr_res.retry_reasons if st.asr_res and st.asr_res.retry_reasons else ())
            or st.asr_retry_reasons
        ),
        saved_audio=saved_audio,
        gate_ms=st.gate_ms,
        sync_ms=st.sync_ms,
        refine_init_ms=st.prep_ms + (refined.init_ms if refined else 0),
        deliver_ms=deliver_ms,
        total_ms=_elapsed_ms(st.t_total0),
        queue_wait_ms=st.queue_wait_ms,
        ctx_chars=refined.context_chars if refined else 0,
        ctx_chunks=refined.context_chunks if refined else 0,
        mode=st.eff_mode,
        ctx_fallback=eff_ctx_fb,
        workspace_cwd=st.workspace_cwd,
        utterance_id=st.utterance_id,
        record_ts_iso=st.record_ts_iso,
        inline_hotwords_apply=inline_hotwords_apply,
    )


def _is_valid_transcript_token(
    val: str,
    pattern: re.Pattern[str],
    *,
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
    extra_secrets: Sequence[str] = (),
) -> bool:
    if not val or ".." in val or not pattern.fullmatch(val):
        return False
    if _SUSPICIOUS_SESSION_SECRET_RE.search(val):
        return False
    return redact_secrets(val, env, cfg=cfg, extra_secrets=extra_secrets) == val


def _extract_transcript_agent_fields(
    res: PipelineResult,
    eff_mode: str,
    *,
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
    extra_secrets: Sequence[str] = (),
) -> tuple[str | None, str | None]:
    """Return validated ``(agent, agent_session_id)`` for ``agent`` mode only.

    Rejects synthetic placeholders, malformed identifiers, and secret-like strings
    (e.g. untrusted cross-boundary SSH remote probe payloads) so sensitive values
    are never written to monthly transcript archives.
    """
    if eff_mode != "agent" or res.session is None:
        return None, None
    m = getattr(res.session, "match", None)
    if m is None:
        return None, None
    raw_cli = str(getattr(m, "cli", "") or "").strip().lower()
    raw_sid = str(getattr(m, "session_id", "") or "").strip()
    matched_by = str(getattr(m, "matched_by", "") or "").strip().lower()
    if matched_by == "remote_cwd_only" or raw_cli in ("workspace", "remote"):
        return None, None
    if not _is_valid_transcript_token(
        raw_cli, _TRANSCRIPT_AGENT_RE, env=env, cfg=cfg, extra_secrets=extra_secrets
    ):
        return None, None
    agent: str | None = raw_cli
    origin = str(getattr(m, "origin", "") or "").strip().lower()
    host_name = str(getattr(m, "host_name", "") or "").strip()
    is_remote = (
        origin == "remote"
        or bool(host_name)
        or matched_by == "remote"
        or matched_by.startswith("remote_")
    )
    sid_pattern = _TRANSCRIPT_REMOTE_SESSION_ID_RE if is_remote else _TRANSCRIPT_SESSION_ID_RE
    agent_sid: str | None = None
    if (
        raw_sid
        and not raw_sid.lower().startswith("pending-")
        and _is_valid_transcript_token(
            raw_sid, sid_pattern, env=env, cfg=cfg, extra_secrets=extra_secrets
        )
    ):
        agent_sid = raw_sid
    return agent, agent_sid


def _build_transcript_archive_record(
    res: PipelineResult,
    *,
    utterance_id: str,
    ts_iso: str,
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
    extra_secrets: Sequence[str] = (),
    version: str | None = None,
    build_id: str | None = None,
) -> dict[str, Any]:
    """Build the canonical 16-field flat transcript record (strictly zero context/hotwords/secrets)."""
    asr_res = res.asr
    ref_res = res.refined
    asr_provider = (asr_res.provider if asr_res else "").strip()
    asr_model = (asr_res.model if asr_res else "").strip()
    asr_draft = asr_res.text.strip() if asr_res else ""
    ref_prov_low = (ref_res.provider if ref_res else "").strip().lower()
    is_single_hop = bool(
        asr_res
        and asr_res.is_single_hop_refined
        and (
            ref_res is None
            or ref_res.used_fallback == "single_hop_passthrough"
            or ref_prov_low in ("", "off", "none")
        )
    )
    if is_single_hop:
        refiner_provider: str | None = None
        refiner_model: str | None = None
        refiner_fallback = False
        draft: str | None = None
    elif ref_res is None or ref_prov_low in ("", "off", "none"):
        refiner_provider = None
        refiner_model = None
        refiner_fallback = False
        draft = asr_draft
    else:
        refiner_provider = ref_res.provider.strip() or None
        refiner_model = (
            sanitize_model_display(
                ref_res.model,
                redact_fn=lambda s: redact_secrets(
                    s, env, cfg=cfg, extra_secrets=extra_secrets
                ),
                max_len=128,
            )
            or None
        )
        fb_val = (ref_res.used_fallback or "").strip()
        refiner_fallback = bool(fb_val and fb_val != "single_hop_passthrough")
        draft = asr_draft

    eff_mode = "general" if res.mode == "general" else "agent"
    agent, agent_session_id = _extract_transcript_agent_fields(
        res, eff_mode, env=env, cfg=cfg, extra_secrets=extra_secrets
    )

    eff_version = __version__ if version is None else version
    eff_build_id = compute_package_build_id() if build_id is None else build_id

    return {
        "id": utterance_id,
        "ts": ts_iso,
        "mode": eff_mode,
        "agent": agent,
        "agent_session_id": agent_session_id,
        "duration_sec": round(float(res.gate.duration_sec), 2) if res.gate is not None else 0.0,
        "asr_provider": asr_provider,
        "asr_model": asr_model,
        "refiner_provider": refiner_provider,
        "refiner_model": refiner_model,
        "refiner_fallback": refiner_fallback,
        "draft": draft,
        "final": res.final_text.strip(),
        "audio_file": None,
        "version": eff_version,
        "build_id": eff_build_id,
    }


def _maybe_spawn_utterance_archive(
    *,
    cfg: Config,
    env: Mapping[str, str],
    raw_wav: bytes | str | Path,
    st: _Stage1State,
    res: PipelineResult,
    audio_source: str,
    archive_sink: Callable[[threading.Thread], None] | None,
    creds: ProviderCredentials | None = None,
    stop_evt: threading.Event | None = None,
    transcode_timeout_sec: float | None = None,
    shutdown_grace_sec: float | None = None,
    version: str | None = None,
    build_id: str | None = None,
) -> threading.Thread | None:
    """Spawn one ordered background archive task (audio first -> transcript JSONL) after delivery."""
    if audio_source in ("selftest_wav", "probe_route"):
        return None
    # Deliberate: retry replays an already gate-processed/trimmed failed/ WAV (and may be run multiple
    # times on the same file), so allow transcripts/ archival on retry while skipping save_audio to avoid
    # duplicating or mislabeling processed clips as raw recordings in archive/audio/.
    want_audio = bool(cfg.archive.save_audio and audio_source != "retry")
    want_transcripts = bool(cfg.archive.save_transcripts)
    if not (want_audio or want_transcripts):
        return None
    if not res.ok or res.asr is None:
        return None
    if res.asr_missed_chunks > 0 or st.asr_missed_chunks > 0:
        return None
    is_inline_command = _derive_delivery_status(res, dry_run=False) == "inline_command"
    if not res.final_text.strip() and not is_inline_command:
        return None
    try:
        rec_ts = st.record_ts if st.record_ts > 0.0 else time.time()
        uid = res.utterance_id or st.utterance_id or generate_utterance_id(rec_ts)
        ts_iso = res.record_ts_iso or st.record_ts_iso or format_local_iso_ts(rec_ts)

        arch_bytes = b""
        audio_dir: Path | None = None
        if want_audio:
            try:
                if isinstance(raw_wav, (bytes, bytearray, memoryview)):
                    arch_bytes = bytes(raw_wav)
                else:
                    arch_bytes = Path(raw_wav).read_bytes()
                if not arch_bytes and st.gate is not None and st.gate.wav_bytes:
                    arch_bytes = st.gate.wav_bytes
                audio_dir = resolve_archive_audio_dir(env, create=True)
            except Exception:
                arch_bytes = b""
                audio_dir = None

        transcripts_dir: Path | None = None
        extra_secrets: tuple[str, ...] = ()
        if want_transcripts:
            eff_creds = creds if creds is not None else resolve_credentials(cfg, env)
            extra_secrets = tuple(eff_creds.all_secret_values())
        eff_version = __version__ if version is None else version
        if build_id is not None:
            eff_build_id = build_id
        elif want_transcripts:
            eff_build_id = compute_package_build_id()
        else:
            eff_build_id = ""
        rec = _build_transcript_archive_record(
            res,
            utterance_id=uid,
            ts_iso=ts_iso,
            env=env,
            cfg=cfg,
            extra_secrets=extra_secrets,
            version=eff_version,
            build_id=eff_build_id,
        )
        if want_transcripts:
            if rec["draft"] is not None:
                rec["draft"] = redact_secrets(
                    rec["draft"], env, cfg=cfg, extra_secrets=extra_secrets
                )
            rec["final"] = redact_secrets(
                rec["final"], env, cfg=cfg, extra_secrets=extra_secrets
            )
            try:
                transcripts_dir = resolve_archive_transcripts_dir(env, create=True)
            except Exception:
                transcripts_dir = None

        spawn_kw: dict[str, Any] = {
            "utterance_id": uid,
            "record_ts": rec_ts,
            "ts_iso": ts_iso,
            "mode": rec["mode"],
            "agent": rec["agent"],
            "agent_session_id": rec["agent_session_id"],
            "duration_sec": rec["duration_sec"],
            "asr_provider": rec["asr_provider"],
            "asr_model": rec["asr_model"],
            "refiner_provider": rec["refiner_provider"],
            "refiner_model": rec["refiner_model"],
            "refiner_fallback": rec["refiner_fallback"],
            "draft": rec["draft"],
            "final": rec["final"],
            "version": rec["version"],
            "build_id": rec["build_id"],
            "raw_wav_bytes": arch_bytes,
            "save_audio": bool(want_audio and audio_dir is not None and arch_bytes),
            "save_transcripts": bool(want_transcripts and transcripts_dir is not None),
            "audio_max_count": cfg.archive.audio_max_count,
            "audio_dir": audio_dir,
            "transcripts_dir": transcripts_dir,
            "stop_evt": stop_evt,
        }
        if transcode_timeout_sec is not None:
            spawn_kw["transcode_timeout_sec"] = transcode_timeout_sec
        if shutdown_grace_sec is not None:
            spawn_kw["shutdown_grace_sec"] = shutdown_grace_sec
        th = spawn_utterance_archive(**spawn_kw)
        if th is not None and archive_sink is not None:
            archive_sink(th)
        return th
    except Exception:
        return None


def _is_ephemeral_workspace_snapshot(snap: SessionSnapshot | None) -> bool:
    """Return True for synthetic workspace-only snapshots that must never own a stateful ACP thread."""
    if snap is None:
        return False
    cli = (getattr(snap.match, "cli", "") or "").strip().lower()
    matched_by = (getattr(snap.match, "matched_by", "") or "").strip().lower()
    return cli == "workspace" or matched_by == "remote_cwd_only"


LOCAL_OPTIONAL_CONTEXT_SOFT_CAP_SEC: float = 2.5
ONCE_ARCHIVE_TRANSCODE_BUDGET_SEC: float = 9.0
ONCE_ARCHIVE_WAIT_SAFETY_SEC: float = 15.0


def _snap_state_key(snap: SessionSnapshot | None) -> str:
    """Return internal account-scoped state/refiner key while preserving public ``session_key``."""
    if snap is None:
        return ""
    return str(getattr(snap, "state_key", "") or snap.session_key or "")


def _capture_grokbot_origin_selection(
    win: ForegroundWindow | None,
    *,
    home: Path | None,
    env: Mapping[str, str] | None,
) -> tuple[GrokbotSelection | None, bool]:
    """Capture O(1) Grok Bot ``(account, agentId)`` at recording start when foreground is Grok Bot."""
    if win is None or win.origin_drifted or not is_grokbot_desktop_window(win):
        return None, False
    return read_grokbot_selection(home=home, env=env), True


def _resolve_stage1_context(
    st: _Stage1State,
    *,
    cfg: Config,
    env: Mapping[str, str],
    tracker: SessionTracker,
    platform: Any,
    origin_window: ForegroundWindow | None,
    window_title_override: str | None,
    audio_source: str,
    explicit_mode: str,
    cancel_check: Callable[[], bool] | None,
    cancel_token: CancelToken | None = None,
    seq_id: int | None = None,
    optional_soft_cap_sec: float = LOCAL_OPTIONAL_CONTEXT_SOFT_CAP_SEC,
    attach_single_hop: bool = False,
    attach_general_history: bool = False,
    defer_single_hop_prior_fallback: bool = False,
    known_cwds_override: Sequence[str] | None = None,
    grokbot_origin_selection: GrokbotSelection | None = None,
    grokbot_origin_checked: bool = False,
    general_history: GeneralHistoryStore | None = None,
    isolate_session: bool = False,
    allow_fast: bool = True,
) -> Any:
    """Shared real window routing, session/IDE/desktop context resolution, and hotwords builder."""
    t_sync0 = time.monotonic()

    def _checkpoint() -> None:
        _raise_if_cancelled(cancel_token, cancel_check=cancel_check)

    def _opt_expired(dl: float | None) -> bool:
        rem = remaining(dl)
        return rem is not None and rem <= 0.0

    win = origin_window or (platform.get_foreground_window() if platform else ForegroundWindow())
    st.win = win
    st.window_category = _classify_window_for_platform(win, platform)
    should_sync, eff_mode = _resolve_pipeline_window_routing(
        win,
        platform=platform,
        origin_window=origin_window,
        window_title_override=window_title_override,
        audio_source=audio_source,
        explicit_mode=explicit_mode,
        env=env,
    )
    st.should_sync = should_sync
    st.eff_mode = eff_mode
    st.remote_vetoed = False
    extra_hw: list[str] = []
    origin_drifted = bool(win.origin_drifted and window_title_override is None)
    eff_cancel: Any = cancel_token if cancel_token is not None else cancel_check
    real_tracker = type(tracker) is SessionTracker
    stage1_opt_dl = deadline_after(optional_soft_cap_sec)

    _checkpoint()
    if should_sync and not origin_drifted:
        if window_title_override is None:
            sync_kwargs: dict[str, Any] = {
                "window_title": win.title,
                "window_tty": win.tty,
                "window_cwd": win.cwd,
                "window_pid": win.pid,
                "window_process": win.process,
                "bundle_id": win.bundle_id,
                "document": win.document,
                "tmux_socket": win.tmux_socket,
                "tmux_pane": win.tmux_pane,
                "cancel_token": eff_cancel,
                "cold_start_fallback": cfg.refiner.cold_start_fallback,
            }
            if real_tracker:
                sync_kwargs["optional_deadline"] = stage1_opt_dl
                if seq_id is not None:
                    sync_kwargs["seq_id"] = seq_id
            if win.tty_ambiguous or win.ghostty_window_fallback:
                sync_kwargs["allow_unscoped_fallback"] = False
            st.snap = tracker.sync_session(**sync_kwargs)
        else:
            ov_kwargs: dict[str, Any] = {
                "window_title": window_title_override,
                "cancel_token": eff_cancel,
                "cold_start_fallback": cfg.refiner.cold_start_fallback,
            }
            if real_tracker:
                ov_kwargs["optional_deadline"] = stage1_opt_dl
                if seq_id is not None:
                    ov_kwargs["seq_id"] = seq_id
            st.snap = tracker.sync_session(**ov_kwargs)
        _checkpoint()
        st.remote_vetoed = bool(getattr(tracker, "last_sync_remote_vetoed", False))
        route_ev = getattr(tracker, "last_route_evidence", None)
        eff_ws_raw = (
            (getattr(route_ev, "resolved_cwd", "") or getattr(route_ev, "tmux_pane_cwd", ""))
            if route_ev is not None
            else ""
        ) or win.cwd
        if (
            st.snap is None
            and window_title_override is None
            and eff_ws_raw
            and not st.remote_vetoed
            and not getattr(tracker, "last_sync_target_drifted", False)
        ):
            eff_wsl = _effective_is_wsl(env=env)
            safe_cwd = _resolve_safe_local_dir(eff_ws_raw, wsl=eff_wsl)
            if safe_cwd and not _is_broad_or_unsafe_workspace_dir(
                safe_cwd, getattr(tracker, "home", None), wsl=eff_wsl
            ):
                st.workspace_cwd = safe_cwd
                opt_dl = stage1_opt_dl
                if not _opt_expired(opt_dl):
                    _checkpoint()
                    if real_tracker:
                        extra_hw = tracker.build_workspace_hotwords(
                            st.workspace_cwd, deadline=opt_dl, cancel_token=eff_cancel
                        )
                    else:
                        extra_hw = tracker.build_workspace_hotwords(st.workspace_cwd)
                has_zt_cli = bool(
                    route_ev is not None
                    and getattr(route_ev, "zero_turn_cli", "")
                    and not getattr(route_ev, "zero_turn_ambiguous", False)
                )
                _checkpoint()
                if (
                    not _opt_expired(opt_dl)
                    and has_zt_cli
                    and cfg.refiner.cold_start_fallback != "off"
                    and (zt_fn := getattr(tracker, "resolve_zero_turn_prior", None)) is not None
                ):
                    zt_kwargs: dict[str, Any] = {
                        "route_evidence": route_ev,
                        "cold_start_fallback": cfg.refiner.cold_start_fallback,
                        "record_pending": (audio_source != "probe_route"),
                    }
                    if real_tracker:
                        zt_kwargs["deadline"] = opt_dl
                        zt_kwargs["cancel_token"] = eff_cancel
                    zt_prior_chunk, zt_prior_hw = zt_fn(st.workspace_cwd, **zt_kwargs)
                    if zt_prior_hw:
                        extra_hw = _dedupe_hotwords_ci([*extra_hw, *zt_prior_hw])
                        st.ctx_fallback = "prior_hotwords"
                    if zt_prior_chunk:
                        # Keep candidate prior chunk in preparation state only: single-hop marks
                        # "prior_session" after attaching below, and two-stage reports it from
                        # RefinerResult.used_prior_session so budget-trimmed priors are not misreported.
                        st.unbound_prior_chunk = zt_prior_chunk
                elif (
                    not _opt_expired(opt_dl)
                    and cfg.refiner.cold_start_fallback != "off"
                    and (prior_hw_fn := getattr(tracker, "get_workspace_prior_hotwords", None))
                    is not None
                ):
                    ph_kwargs: dict[str, Any] = {
                        "scope": "cli",
                        "cold_start_fallback": cfg.refiner.cold_start_fallback,
                    }
                    if real_tracker:
                        ph_kwargs["deadline"] = opt_dl
                        ph_kwargs["cancel_token"] = eff_cancel
                    if prior_hw := prior_hw_fn(st.workspace_cwd, **ph_kwargs):
                        extra_hw = _dedupe_hotwords_ci([*extra_hw, *prior_hw])
                        st.ctx_fallback = "prior_hotwords"
    elif not origin_drifted and eff_mode == "agent" and (win.process or win.bundle_id):
        is_agy_ide = is_antigravity_ide_window(win)
        is_rem_ide = is_remote_ide_window(win)
        if is_rem_ide:
            st.remote_vetoed = True
        skip_legacy_agy = bool(
            is_agy_ide
            and not (getattr(win, "document", "") or "").strip()
            and (win.title or "").strip().lower() in _AGY_DESKTOP_REJECT_TITLES
        )
        opt_dl = stage1_opt_dl
        agy_db_veto: list[str] = []
        if is_agy_ide and not is_rem_ide and not skip_legacy_agy and not _opt_expired(opt_dl):
            _checkpoint()
            ide_match = resolve_antigravity_ide_session_by_title(
                win.title,
                home=tracker.home,
                env=env,
                veto_out=agy_db_veto,
                deadline=opt_dl,
                cancel_token=cancel_token,
            )
            _checkpoint()
            if ide_match is not None:
                if ide_match.cwd:
                    st.workspace_cwd = ide_match.cwd
                if real_tracker:
                    st.snap = tracker.sync_ide_session(
                        ide_match,
                        cold_start_fallback=cfg.refiner.cold_start_fallback,
                        optional_deadline=opt_dl,
                        cancel_token=eff_cancel,
                    )
                else:
                    st.snap = tracker.sync_ide_session(
                        ide_match, cold_start_fallback=cfg.refiner.cold_start_fallback
                    )
                if st.snap is not None:
                    st.agy_bound_sid = st.snap.match.session_id or ide_match.session_id
        _checkpoint()
        if st.snap is None and not skip_legacy_agy and not agy_db_veto and not _opt_expired(opt_dl):
            st.workspace_cwd = resolve_ide_workspace_cwd(
                win,
                home=tracker.home,
                known_cwds=(
                    known_cwds_override
                    if known_cwds_override is not None
                    else tracker.active_session_cwds()
                ),
                env=env,
            )
            _checkpoint()
            if st.workspace_cwd and is_agy_ide and not _opt_expired(opt_dl):
                ide_match = resolve_antigravity_ide_session(
                    st.workspace_cwd, home=tracker.home, env=env
                )
                _checkpoint()
                if ide_match is not None:
                    if real_tracker:
                        st.snap = tracker.sync_ide_session(
                            ide_match,
                            cold_start_fallback=cfg.refiner.cold_start_fallback,
                            optional_deadline=opt_dl,
                            cancel_token=eff_cancel,
                        )
                    else:
                        st.snap = tracker.sync_ide_session(
                            ide_match, cold_start_fallback=cfg.refiner.cold_start_fallback
                        )
        _checkpoint()
        if st.snap is None and st.workspace_cwd and not _opt_expired(opt_dl):
            if real_tracker:
                extra_hw = tracker.build_workspace_hotwords(
                    st.workspace_cwd, deadline=opt_dl, cancel_token=eff_cancel
                )
            else:
                extra_hw = tracker.build_workspace_hotwords(st.workspace_cwd)
            _checkpoint()
            if (
                not _opt_expired(opt_dl)
                and cfg.refiner.cold_start_fallback != "off"
                and (prior_hw_fn := getattr(tracker, "get_workspace_prior_hotwords", None))
                is not None
            ):
                ide_scope = "agy_ide" if is_agy_ide else "cli"
                ph_kwargs = {
                    "scope": ide_scope,
                    "cold_start_fallback": cfg.refiner.cold_start_fallback,
                }
                if real_tracker:
                    ph_kwargs["deadline"] = opt_dl
                    ph_kwargs["cancel_token"] = eff_cancel
                if prior_hw := prior_hw_fn(st.workspace_cwd, **ph_kwargs):
                    extra_hw = _dedupe_hotwords_ci([*extra_hw, *prior_hw])
                    st.ctx_fallback = "prior_hotwords"
    elif eff_mode == "general" and (win.process or win.bundle_id):
        codex_match = None
        claude_match = None
        grokbot_match = None
        opt_dl = stage1_opt_dl
        allow_desktop_context = (explicit_mode or "auto").strip().lower() != "general"
        if not origin_drifted and is_grokbot_desktop_window(win):
            _checkpoint()
            if grokbot_origin_checked:
                if grokbot_origin_selection is not None:
                    st.grokbot_bound_sid = grokbot_origin_selection.agent_id
                    st.grokbot_bound_account = grokbot_origin_selection.account_encoded
                    if not _opt_expired(opt_dl):
                        cur_sel = read_grokbot_selection(
                            home=tracker.home,
                            env=env,
                            deadline=opt_dl,
                        )
                        if (
                            cur_sel is None
                            or cur_sel.account_encoded != grokbot_origin_selection.account_encoded
                            or cur_sel.agent_id != grokbot_origin_selection.agent_id
                        ):
                            st.win = replace(win, origin_drifted=True)
                            origin_drifted = True
                        elif allow_desktop_context:
                            grokbot_match = resolve_grokbot_desktop_session(
                                home=tracker.home,
                                env=env,
                                deadline=opt_dl,
                                selection=cur_sel,
                            )
                else:
                    cur_sel = (
                        read_grokbot_selection(
                            home=tracker.home,
                            env=env,
                            deadline=opt_dl,
                        )
                        if not _opt_expired(opt_dl)
                        else None
                    )
                    if cur_sel is not None:
                        st.win = replace(win, origin_drifted=True)
                        origin_drifted = True
                    else:
                        st.grokbot_guard_unselected = True
            else:
                grok_sel = (
                    read_grokbot_selection(
                        home=tracker.home,
                        env=env,
                        deadline=opt_dl,
                    )
                    if not _opt_expired(opt_dl)
                    else None
                )
                if grok_sel is not None:
                    st.grokbot_bound_sid = grok_sel.agent_id
                    st.grokbot_bound_account = grok_sel.account_encoded
                    if allow_desktop_context:
                        grokbot_match = resolve_grokbot_desktop_session(
                            home=tracker.home,
                            env=env,
                            deadline=opt_dl,
                            selection=grok_sel,
                        )
                else:
                    st.grokbot_guard_unselected = True
        elif not origin_drifted and allow_desktop_context and not _opt_expired(opt_dl):
            _checkpoint()
            if is_codex_desktop_window(win):
                codex_match = resolve_codex_desktop_session_by_title(
                    win.title,
                    home=tracker.home,
                    env=env,
                    deadline=opt_dl,
                    cancel_token=cancel_token,
                )
            elif is_claude_desktop_window(win):
                claude_match = resolve_claude_desktop_session_by_title(
                    win.title,
                    page_url=getattr(win, "page_url", ""),
                    home=tracker.home,
                    env=env,
                    deadline=opt_dl,
                )
        _checkpoint()
        if codex_match is not None:
            eff_mode = "agent"
            st.eff_mode = "agent"
            st.workspace_cwd = codex_match.cwd
            st.codex_promoted_sid = codex_match.session_id
            if real_tracker:
                st.snap = tracker.sync_ide_session(
                    codex_match,
                    cold_start_fallback=cfg.refiner.cold_start_fallback,
                    optional_deadline=opt_dl,
                    cancel_token=eff_cancel,
                )
            else:
                st.snap = tracker.sync_ide_session(
                    codex_match, cold_start_fallback=cfg.refiner.cold_start_fallback
                )
        elif claude_match is not None:
            eff_mode = "agent"
            st.eff_mode = "agent"
            st.workspace_cwd = claude_match.cwd
            st.claude_promoted_sid = claude_match.session_id
            rk, rsid = _parse_claude_desktop_page_url(getattr(win, "page_url", ""))
            st.claude_promoted_route_id = (
                f"{rk}:{rsid.lower()}" if (rk in ("code", "cowork") and rsid) else ""
            )
            if real_tracker:
                st.snap = tracker.sync_ide_session(
                    claude_match,
                    cold_start_fallback=cfg.refiner.cold_start_fallback,
                    optional_deadline=opt_dl,
                    cancel_token=eff_cancel,
                )
            else:
                st.snap = tracker.sync_ide_session(
                    claude_match, cold_start_fallback=cfg.refiner.cold_start_fallback
                )
        elif grokbot_match is not None:
            if real_tracker:
                grok_snap = tracker.sync_ide_session(
                    grokbot_match,
                    include_git_info=False,
                    cold_start_fallback=cfg.refiner.cold_start_fallback,
                    optional_deadline=opt_dl,
                    cancel_token=eff_cancel,
                )
            else:
                grok_snap = tracker.sync_ide_session(
                    grokbot_match,
                    cold_start_fallback=cfg.refiner.cold_start_fallback,
                )
            if grok_snap is not None and grok_snap.clean_turns:
                eff_mode = "agent"
                st.eff_mode = "agent"
                st.snap = grok_snap

    _checkpoint()
    if (
        eff_mode != "general"
        and st.snap is not None
        and getattr(st.snap, "prior_hotwords_used", False)
        and cfg.refiner.cold_start_fallback != "off"
        and not st.ctx_fallback
    ):
        st.ctx_fallback = "prior_hotwords"

    hw_path = resolve_personal_hotwords_path(env)
    if hw_path is not None:
        hw_table = load_hotwords_table(hw_path, env=env)
        manual_entries = hw_table.entries
        personal_hw = tuple(e.term for e in order_stage1_entries(manual_entries))
        stage2_entries = order_stage2_entries(manual_entries)
        st.vocabulary_hints, st.stage2_overflow_entries = (
            format_stage2_vocabulary_hints_with_overflow(
                stage2_entries,
                ambiguous_aliases=hw_table.ambiguous_aliases,
            )
        )
    else:
        manual_entries = ()
        personal_hw = ()
        st.vocabulary_hints = ""
        st.stage2_overflow_entries = ()
    asr_ctx = tracker.build_asr_context(
        st.snap,
        personal_hotwords=personal_hw,
        workspace_dynamic_hotwords=extra_hw,
        mode=eff_mode,
        language=_resolve_effective_ui_language(cfg, env=env, platform=platform),
    )
    asr_ctx.manual_hotwords_loaded = True
    st.tail_vocabulary = format_dynamic_tail_vocabulary(
        asr_ctx.dynamic_hotwords,
        mode=eff_mode,
        vocabulary_block=st.vocabulary_hints,
        manual_entries=manual_entries,
        personal_hotwords=personal_hw,
    )
    asr_ctx.tail_vocabulary = st.tail_vocabulary
    st.asr_ctx_dialog = asr_ctx.dialog_text
    if attach_single_hop:
        _checkpoint()
        eff_isolate = bool(isolate_session or audio_source in ("selftest_wav", "probe_route"))
        eff_allow_fast = bool(allow_fast and audio_source not in ("selftest_wav", "probe_route"))
        real_skey = _snap_state_key(st.snap)
        is_ephemeral_ws = _is_ephemeral_workspace_snapshot(st.snap)
        sh_tracker: Any = tracker if (st.snap is not None or st.workspace_cwd) else None
        sh_skey = "" if (is_ephemeral_ws or eff_isolate) else real_skey
        if (is_ephemeral_ws or eff_isolate) and real_skey and sh_tracker is not None:
            sh_tracker = _IsolatedSessionTrackerView(
                sh_tracker,
                real_skey,
                allow_prior=(st.snap.cold_start_prior_eligible if st.snap is not None else True),
            )
        sh_general_history: tuple[str, ...] = ()
        sh_general_history_eviction_epoch = 0
        sh_general_app_bucket = ""
        if (
            attach_general_history
            and eff_mode == "general"
            and cfg.refiner.general_history.enabled
            and not st.win.origin_drifted
            and not eff_isolate
        ):
            if general_history is not None and general_history.enabled:
                sh_general_history, sh_general_history_eviction_epoch = (
                    general_history.snapshot_with_epoch(
                        process=st.win.process,
                        bundle_id=st.win.bundle_id,
                    )
                )
            if cfg.refiner.general_history.scope == "app":
                sh_general_app_bucket = normalize_app_bucket_id(
                    process=st.win.process,
                    bundle_id=st.win.bundle_id,
                )
        asr_ctx = attach_single_hop_context(
            cfg,
            asr_ctx,
            tracker=sh_tracker,
            session_key=sh_skey,
            mode=eff_mode,
            workspace_cwd=st.workspace_cwd,
            vocabulary_hints=st.vocabulary_hints,
            unbound_prior_chunk=st.unbound_prior_chunk,
            allow_prior=(st.snap.cold_start_prior_eligible if st.snap is not None else None),
            optional_deadline=stage1_opt_dl,
            cancel_token=eff_cancel,
            general_history=sh_general_history,
            general_history_eviction_epoch=sh_general_history_eviction_epoch,
            general_app_bucket=sh_general_app_bucket,
            origin_drifted=bool(st.win.origin_drifted),
            isolate_session=eff_isolate,
            allow_fast=eff_allow_fast,
        )
        _checkpoint()
        if (
            eff_mode != "general"
            and not defer_single_hop_prior_fallback
            and any(b.startswith("<prior_session_reference") for b in asr_ctx.context_blocks)
        ):
            st.ctx_fallback = "prior_session"
    st.sync_ms = _elapsed_ms(t_sync0)
    return asr_ctx


def _execute_audio_gate(
    st: _Stage1State,
    raw_wav: bytes | str | Path,
    *,
    cfg: Config,
    platform: Any,
    audio_source: str,
    cancel_token: CancelToken | None,
    cancel_check: Callable[[], bool] | None,
    cancel_reason_fn: Callable[[], str],
    recorder_lost: bool = False,
) -> bool:
    """Run Stage 1 audio gating into ``st``; return True when audio passed and should enter Stage 1."""
    def _checkpoint() -> None:
        _raise_if_cancelled(
            cancel_token, cancel_check=cancel_check, cancel_reason_fn=cancel_reason_fn
        )

    if isinstance(raw_wav, (bytes, bytearray)) and len(raw_wav) == 0:
        _checkpoint()
        st.switched_fallback = (
            bool(platform and platform.switch_to_fallback_audio())
            if audio_source in ("pulse", "winmm")
            else False
        )
        st.skipped_reason = "empty_audio"
        return False

    _checkpoint()

    t_gate0 = time.monotonic()
    # Retry replays audio that already passed capture gating (and may be shorter or have fewer voiced
    # floor-exceeding noise samples after prior trimming); cap duration/voiced gates to built-in defaults
    # and skip re-trimming so elevated user thresholds do not reject valid failed/ clips.
    is_retry = audio_source == "retry"
    reject_steady_noise = (
        audio_source not in ("retry", "file", "selftest_wav")
        and not recorder_lost
    )
    gate = process_wav(
        raw_wav,
        cfg.audio,
        min_duration_sec=min(cfg.audio.min_duration_sec, AudioConfig.min_duration_sec) if is_retry else None,
        min_voiced_sec=min(cfg.audio.min_voiced_sec, AudioConfig.min_voiced_sec) if is_retry else None,
        silence_trim="off" if is_retry else None,
        reject_steady_noise=reject_steady_noise,
    )
    st.gate = gate
    st.gate_ms = _elapsed_ms(t_gate0)
    if not gate.passed:
        _checkpoint()
        st.switched_fallback = bool(
            gate.all_zero
            and gate.reason == "silence"
            and audio_source == "pulse"
            and platform
            and platform.switch_to_fallback_audio()
        )
        if (
            gate.all_zero
            and gate.reason == "silence"
            and audio_source == "avfoundation"
            and gate.duration_sec > 0.5
        ):
            st.skipped_reason = "mic_no_stream"
        else:
            st.skipped_reason = gate.reason
        return False

    _checkpoint()
    return True


def _execute_stage1(
    st: _Stage1State,
    raw_wav: bytes | str | Path,
    *,
    cfg: Config,
    env: Mapping[str, str],
    tracker: SessionTracker,
    eff_asr: BaseAsrProvider,
    eff_refiner: BaseRefiner,
    platform: Any,
    origin_window: ForegroundWindow | None,
    window_title_override: str | None,
    audio_source: str,
    explicit_mode: str,
    seq_id: int,
    max_chunk_sec: float | None,
    is_current_seq: Callable[[int], bool] | None,
    is_cancelled: Callable[[], bool] | None,
    cancel_token: CancelToken | None,
    cancel_check: Callable[[], bool] | None,
    cancel_reason_fn: Callable[[], str],
    archive_sink: Callable[[threading.Thread], None] | None,
    known_cwds_override: Sequence[str] | None = None,
    recorder_lost: bool = False,
    origin_probe: _OriginWindowProbe | None = None,
    origin_resolve_timeout_sec: float = 4.0,
    gate_done: bool = False,
    general_history: GeneralHistoryStore | None = None,
    isolate_session: bool = False,
    allow_fast: bool = True,
) -> None:
    def _checkpoint() -> None:
        _raise_if_cancelled(
            cancel_token, cancel_check=cancel_check, cancel_reason_fn=cancel_reason_fn
        )

    if not gate_done:
        if not _execute_audio_gate(
            st,
            raw_wav,
            cfg=cfg,
            platform=platform,
            audio_source=audio_source,
            cancel_token=cancel_token,
            cancel_check=cancel_check,
            cancel_reason_fn=cancel_reason_fn,
            recorder_lost=recorder_lost,
        ):
            return
    else:
        _checkpoint()

    assert st.gate is not None
    gate = st.gate

    _ = archive_sink

    eff_origin_win = origin_window
    grokbot_origin_sel: GrokbotSelection | None = None
    grokbot_origin_checked = False
    if origin_probe is not None:
        eff_origin_win = origin_probe.resolve(
            origin_resolve_timeout_sec, cancel_token=cancel_token
        )
        st.win = eff_origin_win
        grokbot_origin_sel = origin_probe.grokbot_selection
        grokbot_origin_checked = origin_probe.grokbot_checked
        _checkpoint()

    asr_ctx = _resolve_stage1_context(
        st,
        cfg=cfg,
        env=env,
        tracker=tracker,
        platform=platform,
        origin_window=eff_origin_win,
        window_title_override=window_title_override,
        audio_source=audio_source,
        explicit_mode=explicit_mode,
        cancel_check=cancel_check,
        cancel_token=cancel_token,
        seq_id=seq_id,
        attach_single_hop=_is_single_hop_asr_provider(eff_asr),
        attach_general_history=bool(
            _is_single_hop_asr_provider(eff_asr)
            and getattr(eff_asr, "supports_general_history", False)
        ),
        defer_single_hop_prior_fallback=bool(
            getattr(eff_asr, "reports_used_prior_session", False)
        ),
        known_cwds_override=known_cwds_override,
        grokbot_origin_selection=grokbot_origin_sel,
        grokbot_origin_checked=grokbot_origin_checked,
        general_history=general_history,
        isolate_session=isolate_session,
        allow_fast=allow_fast,
    )

    _checkpoint()

    if (
        audio_source != "selftest_wav"
        and _may_run_stage2_refiner(cfg, eff_refiner, eff_asr)
        and (prep_fn := getattr(eff_refiner, "prepare_session", None)) is not None
    ):
        t_prep0 = time.monotonic()
        try:
            prep_skey = (
                ""
                if _is_ephemeral_workspace_snapshot(st.snap)
                else _snap_state_key(st.snap)
            )
            prep_fn(prep_skey)
        except Exception:
            pass
        st.prep_ms = _elapsed_ms(t_prep0)

    _checkpoint()

    try:
        asr_res, chunk_count, chunk_secs = _transcribe_wav_chunks(
            gate.wav_bytes,
            eff_asr=eff_asr,
            asr_ctx=asr_ctx,
            floor_dbfs=cfg.audio.floor_dbfs,
            audio_cfg=cfg.audio,
            gain_db=gate.gain_db,
            max_chunk_sec=max_chunk_sec,
            seq_id=seq_id,
            is_current_seq=is_current_seq,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
            state_out=st,
        )
    except Exception as asr_exc:
        if c_rsn := cancel_reason_fn():
            if c_rsn in _HARD_CANCEL_REASONS or (
                isinstance(asr_exc, AsrError) and "cancelled" in str(asr_exc).lower()
            ):
                raise OperationCancelled(c_rsn) from None
        raise
    st.asr_res = asr_res
    st.asr_chunks = chunk_count
    st.asr_chunk_secs = chunk_secs
    if res_chunk_ms := tuple(getattr(asr_res, "chunk_ms", ()) or ()):
        st.asr_chunk_ms = res_chunk_ms
    st.asr_missed_chunks = max(0, int(getattr(asr_res, "missed_chunks", 0) or 0))
    st.asr_retries = max(0, int(getattr(asr_res, "retries", 0) or 0))
    st.asr_retry_reasons = cap_asr_retry_reasons(getattr(asr_res, "retry_reasons", ()))
    _checkpoint()
    if not asr_res.text.strip():
        st.skipped_reason = "empty_asr"


def _is_refiner_disabled(refiner: Any, refiner_provider: str = "") -> bool:
    prov = (refiner_provider or "").strip().lower()
    if prov in ("off", "none", "false", "0", "disabled"):
        return True
    if refiner is None:
        return False
    if isinstance(refiner, NoopRefiner):
        return True
    rprov = str(getattr(refiner, "provider_name", "off") or "").strip().lower()
    return rprov in ("", "off", "none", "false", "0", "disabled")


def _maybe_commit_general_history(
    *,
    general_history: GeneralHistoryStore | None,
    st: _Stage1State,
    audio_source: str,
    no_paste: bool,
    delivery_failed: bool,
    paste_out: PasteOutcome | None,
    ref_res: RefinerResult | None,
    final_text: str,
    asr_provider: Any = None,
    refiner: Any = None,
    refiner_provider: str = "",
    redact_text_fn: Callable[[str], str] | None = None,
    env: Mapping[str, str] | None = None,
    can_commit_fn: Callable[[], bool] | None = None,
    on_committed: Callable[[], None] | None = None,
) -> bool:
    """Strictly admit confirmed pasted ``general`` refined text (including single-hop passthrough)."""
    is_single_hop_history_asr = bool(
        ref_res is not None
        and ref_res.used_fallback == "single_hop_passthrough"
        and getattr(asr_provider, "single_hop", False)
        and getattr(asr_provider, "supports_general_history", False)
    )
    if (
        general_history is None
        or not general_history.enabled
        or general_history.frozen
        or st.eff_mode != "general"
        or audio_source in ("selftest_wav", "retry", "file", "probe_route")
        or no_paste
        or delivery_failed
        or paste_out is None
        or not bool(paste_out.pasted)
        or st.win.origin_drifted
        or st.asr_missed_chunks != 0
        or ref_res is None
        or not final_text.strip()
        or (not is_single_hop_history_asr and _is_refiner_disabled(refiner, refiner_provider))
    ):
        return False
    is_valid_ref = (
        not ref_res.used_fallback
        and not ref_res.draft_backfilled
        and ref_res.provider not in ("", "off")
    ) or (ref_res.used_fallback == "single_hop_passthrough")
    if not is_valid_ref:
        return False
    if can_commit_fn is not None and not can_commit_fn():
        return False
    eff_redact: Callable[[str], str] = (
        redact_text_fn
        if redact_text_fn is not None
        else (lambda s: redact_secrets(s, env if env is not None else {}))
    )
    stored = general_history.append(
        final_text,
        process=st.win.process,
        bundle_id=st.win.bundle_id,
        ts=st.record_ts or time.time(),
        redact_fn=eff_redact,
    )
    if stored and on_committed is not None:
        try:
            on_committed()
        except Exception:
            pass
    return stored


def _resolve_recent_utterance_scope_key(st: _Stage1State, *, history_gen: int = 0) -> str:
    """Derive isolated scope key for in-memory ``RecentUtteranceBuffer`` (empty disables cross-turn reuse)."""
    if st.win.origin_drifted:
        return ""
    if st.eff_mode != "general":
        if skey := _snap_state_key(st.snap):
            return f"session:{skey}"
        if ws := (st.workspace_cwd or "").strip():
            return f"ws:{ws}"
        return ""
    app_scope = normalize_app_bucket_id(process=st.win.process, bundle_id=st.win.bundle_id)
    if not app_scope:
        return ""
    full_title = " ".join((st.win.title or "").split())
    if len(full_title) > 80:
        title_hash = hashlib.sha256(full_title.encode("utf-8")).hexdigest()[:12]
        win_title = f"{full_title[:80]}#{title_hash}"
    else:
        win_title = full_title
    has_hwnd = st.win.hwnd > 0
    if not has_hwnd and not win_title:
        return ""
    parts = [f"app:{app_scope}"]
    if has_hwnd:
        parts.append(f"hwnd:{st.win.hwnd}")
    if win_title:
        parts.append(f"title:{win_title}")
    if history_gen > 0:
        parts.append(f"gen:{history_gen}")
    return "|".join(parts)


def _inline_after_delivery(
    inline_hw: InlineHotwordParseResult | None,
    missed_chunks: int,
) -> InlineHotwordParseResult | None:
    """Return parse result eligible for post-delivery inline hotword handling, else None."""
    if missed_chunks != 0 or inline_hw is None:
        return None
    if (
        inline_hw.kind == "mixed"
        or SECRET_REJECTED_REASON in inline_hw.rejected_reasons
        or (
            inline_hw.kind == "normal"
            and inline_hw.had_sentinel
            and inline_hw.parse_error is None
            and not inline_hw.ops
            and any(c in PARSE_REJECT_REASON_CODES for c in inline_hw.reason_codes)
        )
    ):
        return inline_hw
    return None


def _changed_inline_scope(
    st: _Stage1State,
    apply_res: InlineHotwordApplyResult | None,
    *,
    history_gen: int = 0,
) -> str:
    """Return recent-utterance scope to clear when inline hotword ops actually changed disk state."""
    if apply_res is None or not apply_res.changed:
        return ""
    return _resolve_recent_utterance_scope_key(st, history_gen=history_gen)


def _is_recent_candidate(res: PipelineResult) -> bool:
    """Shared eligibility gate for recording a completed body ``PipelineResult`` into recent buffer.

    Caller MUST invoke only on completed body results (never pure_command or cancelled results)
    and keep buffer presence, config flag, dry-run/no-paste, and daemon generation gates outside.
    """
    return bool(
        res.ok
        and (res.mode != "general" or (res.paste is not None and bool(res.paste.pasted)))
        and res.asr_missed_chunks == 0
        and res.audio_source not in ("selftest_wav", "probe_route")
        and res.refined is not None
        and not res.refined.used_fallback
        and res.final_text.strip()
    )


def _extract_parse_reject_reason_codes(
    parse_res: InlineHotwordParseResult,
) -> tuple[str, ...]:
    if parse_res.parse_error is not None:
        return ()
    return tuple(c for c in parse_res.reason_codes if c in PARSE_REJECT_REASON_CODES)


def _apply_inline_hotwords_outcome(
    parse_res: InlineHotwordParseResult | None,
    *,
    env: Mapping[str, str],
    dry_run: bool,
    draft: str = "",
    redact_fn: Callable[[str], str] | None = None,
    lang: str = "zh",
) -> InlineHotwordApplyResult | None:
    """Synchronously apply validated inline hotword ops under single-lock CAS (never raises)."""
    if parse_res is None:
        return None
    eff_redact = redact_fn if redact_fn is not None else (lambda s: redact_secrets(s, env))
    if SECRET_REJECTED_REASON in parse_res.rejected_reasons or (
        parse_res.ops and draft and _contains_secret(draft, eff_redact)
    ):
        return InlineHotwordApplyResult(
            applied=False,
            changed=False,
            dry_run=dry_run,
            skipped_reasons=(SECRET_REJECTED_REASON,),
            toast_text=format_inline_hotwords_system_toast(
                "secret_blocked", lang=lang, dry_run=dry_run
            ),
            error=None,
            reason_codes=("secret_blocked",),
        )
    parse_reject_codes = _extract_parse_reject_reason_codes(parse_res)
    if parse_res.kind not in ("pure_command", "mixed"):
        if parse_res.had_sentinel and not parse_res.ops and parse_reject_codes:
            reject_res = InlineHotwordApplyResult(
                applied=False,
                changed=False,
                dry_run=dry_run,
                error=None,
                reason_codes=cap_inline_hotword_reasons(parse_res.reason_codes),
                parse_reject_reason_codes=parse_reject_codes,
            )
            return replace(
                reject_res,
                toast_text=format_inline_hotwords_toast(reject_res, lang=lang),
            )
        return None
    if not parse_res.ops:
        if parse_res.kind == "pure_command":
            err_msg = parse_res.parse_error or "; ".join(parse_res.rejected_reasons) or None
            return InlineHotwordApplyResult(
                applied=False,
                changed=False,
                dry_run=dry_run,
                toast_text=format_inline_hotwords_system_toast(
                    "not_applied", lang=lang, dry_run=dry_run
                ),
                error=err_msg,
                reason_codes=cap_inline_hotword_reasons(parse_res.reason_codes),
            )
        return None
    try:
        app_dir = resolve_app_home_dir(env)
        if app_dir is None:
            return InlineHotwordApplyResult(
                applied=False,
                changed=False,
                dry_run=dry_run,
                toast_text=format_inline_hotwords_system_toast(
                    "write_error", lang=lang, dry_run=dry_run
                ),
                error="cannot resolve app home directory",
                reason_codes=("write_error",),
            )
        apply_res = apply_inline_hotword_ops(
            app_dir,
            parse_res.ops,
            dry_run=dry_run,
            env=env,
            redact_fn=eff_redact,
            lang=lang,
        )
    except Exception as exc:
        return InlineHotwordApplyResult(
            applied=False,
            changed=False,
            dry_run=dry_run,
            toast_text=format_inline_hotwords_system_toast(
                "write_error", lang=lang, dry_run=dry_run
            ),
            error=str(exc),
            reason_codes=("write_error",),
        )
    if (
        parse_reject_codes
        and apply_res.error is None
        and not any(
            c in apply_res.reason_codes
            for c in ("secret_blocked", "lock_busy", "write_error")
        )
    ):
        merged_res = replace(
            apply_res,
            reason_codes=cap_inline_hotword_reasons(
                (*apply_res.reason_codes, *parse_reject_codes)
            ),
            parse_reject_reason_codes=parse_reject_codes,
        )
        apply_res = replace(
            merged_res,
            toast_text=format_inline_hotwords_toast(merged_res, lang=lang),
        )
    if parse_res.kind == "pure_command" and not apply_res.toast_text:
        return replace(
            apply_res,
            toast_text=format_inline_hotwords_system_toast(
                "not_applied", lang=lang, dry_run=dry_run
            ),
        )
    return apply_res


_HIGH_PRIORITY_DELIVERY_HUD_STATES: frozenset[str] = frozenset(
    {
        "paste_failed",
        "paste_failed_retry",
        "partial_asr",
        "partial_asr_unsaved",
        "partial_asr_copied",
        "partial_asr_copied_unsaved",
    }
)

# Existing cross-platform non-centered amber warning HUD state (outside CENTER_HUD_STATES;
# renders amber '!' warning capsule on macOS/Windows and normal urgency=1 on Linux).
_INLINE_HOTWORDS_WARNING_HUD_STATE: str = "refiner_fallback"


def _should_emit_inline_hotwords_toast(
    apply_res: InlineHotwordApplyResult | None,
    *,
    hud_st: str,
    asr_missed_chunks: int = 0,
    delivery_owns_toast: bool = False,
) -> bool:
    """Suppress secondary hotword toast when a delivery failure, partial-ASR warning, or copied notice owns the toast slot."""
    if apply_res is None or not apply_res.toast_text:
        return False
    if asr_missed_chunks > 0 or hud_st in _HIGH_PRIORITY_DELIVERY_HUD_STATES:
        return False
    if delivery_owns_toast:
        return False
    return True


def _inline_hotwords_toast_hud_state(apply_res: InlineHotwordApplyResult) -> str:
    """Choose existing cross-platform HUD toast visual state for hotword feedback.

    Only genuine write errors map to ``"error"``; non-fatal guardrails, skips, lock contention,
    secret blocks, and unmatched removals map to the non-centered amber warning state.
    """
    if "write_error" in apply_res.reason_codes:
        return "error"
    if (
        apply_res.error
        and not apply_res.reason_codes
        and LOCK_BUSY_SKIPPED_REASON not in apply_res.skipped_reasons
    ):
        return "error"
    if apply_res.has_mutation:
        return "done"
    has_warn = bool(
        apply_res.not_found_items
        or apply_res.protected_items
        or apply_res.suppressed_items
        or apply_res.suppress_error_items
        or apply_res.conflict_items
        or apply_res.max_aliases_items
        or apply_res.entry_limit_items
        or apply_res.other_skipped_items
        or apply_res.skipped_reasons
        or any(
            code in PARSE_REJECT_REASON_CODES
            for code in (*apply_res.reason_codes, *apply_res.parse_reject_reason_codes)
        )
    )
    if not has_warn and (
        apply_res.duplicate_items
        or apply_res.case_unchanged_items
        or apply_res.case_mismatch_items
        or apply_res.noop_items
    ):
        return "done"
    return _INLINE_HOTWORDS_WARNING_HUD_STATE


def _build_refine_kwargs(
    st: _Stage1State,
    *,
    tracker: Any,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
    isolate_refiner_session: bool = False,
    recalled_vocabulary: str = "",
    general_history_chunks: tuple[str, ...] = (),
    general_history_cache_key: str = "",
    general_history_eviction_epoch: int = 0,
    general_history_enabled: bool = False,
    recent_utterances: Sequence[RecentUtterance] = (),
    oauth_pinned_profile: str = "",
    oauth_expected_account_sub: str = "",
    supports_oauth_account_pin: bool = False,
    allow_fast: bool = True,
    supports_allow_fast: bool = False,
) -> dict[str, Any]:
    """Build canonical Stage 2 ``refiner.refine`` kwargs shared by daemon and single-shot pipeline."""
    real_skey = _snap_state_key(st.snap)
    is_ephemeral_ws = _is_ephemeral_workspace_snapshot(st.snap)
    ref_session_key = "" if (isolate_refiner_session or is_ephemeral_ws) else real_skey
    ref_tracker: Any = tracker
    ref_workspace_cwd = st.workspace_cwd
    snap_prior_eligible = True if st.snap is None else bool(st.snap.cold_start_prior_eligible)
    if (isolate_refiner_session or is_ephemeral_ws) and real_skey:
        # Deliberate exception: pass empty session_key so stateful refiners (e.g. AgyRefiner)
        # run statelessly without sharing/evicting ACP threads while keeping real st.snap context.
        ref_tracker = _IsolatedSessionTrackerView(
            tracker,
            real_skey,
            allow_prior=snap_prior_eligible,
        )
        if not ref_workspace_cwd and st.snap is not None and st.snap.match.cwd:
            ref_workspace_cwd = st.snap.match.cwd
    elif not snap_prior_eligible and tracker is not None:
        ref_tracker = _IsolatedSessionTrackerView(tracker, "", allow_prior=False)
    if (
        st.eff_mode == "general"
        and not isolate_refiner_session
        and not st.win.origin_drifted
        and general_history_cache_key
    ):
        ref_session_key = general_history_cache_key
    refine_kw: dict[str, Any] = {
        "session_key": ref_session_key,
        "tracker": ref_tracker,
        "fallback_context": st.asr_ctx_dialog,
        "is_cancelled": is_cancelled,
        "cancel_token": cancel_token,
        "mode": st.eff_mode,
        "workspace_cwd": ref_workspace_cwd,
    }
    if st.vocabulary_hints:
        refine_kw["vocabulary_hints"] = st.vocabulary_hints
    if st.tail_vocabulary:
        refine_kw["tail_vocabulary"] = st.tail_vocabulary
    if recalled_vocabulary:
        refine_kw["recalled_vocabulary"] = recalled_vocabulary
    if st.unbound_prior_chunk and snap_prior_eligible:
        refine_kw["unbound_prior_chunk"] = st.unbound_prior_chunk
    general_eligible = (
        st.eff_mode == "general"
        and not isolate_refiner_session
        and not st.win.origin_drifted
    )
    if general_eligible and general_history_chunks:
        refine_kw["general_history"] = general_history_chunks
        refine_kw["general_history_eviction_epoch"] = general_history_eviction_epoch
    if recent_utterances:
        refine_kw["recent_utterances"] = tuple(recent_utterances)
    if supports_oauth_account_pin:
        if oauth_pinned_profile:
            refine_kw["pinned_profile"] = oauth_pinned_profile
        if oauth_expected_account_sub:
            refine_kw["expected_account_sub"] = oauth_expected_account_sub
    if not allow_fast and supports_allow_fast:
        refine_kw["allow_fast"] = False
    return refine_kw


def _execute_stage2_refine(
    st: _Stage1State,
    *,
    refiner: BaseRefiner,
    tracker: Any,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
    cancel_reason_fn: Callable[[], str] | None = None,
    isolate_refiner_session: bool = False,
    general_history: GeneralHistoryStore | None = None,
    will_run_stage2: bool = True,
    recent_utterances: RecentUtteranceBuffer | None = None,
    recent_utterances_gen: int = 0,
    inline_commands_enabled: bool = False,
    oauth_pinned_profile: str = "",
    oauth_expected_account_sub: str = "",
    allow_fast: bool = True,
) -> RefinerResult:
    """Run Stage 2 refinement with unified parameter wiring and ``OperationCancelled`` unwinding."""
    _raise_if_cancelled(
        cancel_token, cancel_check=is_cancelled, cancel_reason_fn=cancel_reason_fn
    )
    assert st.asr_res is not None
    gh_chunks: tuple[str, ...] = ()
    gh_eviction_epoch = 0
    gh_cache_key = ""
    general_history_eligible = bool(
        general_history is not None
        and general_history.enabled
        and will_run_stage2
        and st.eff_mode == "general"
        and not isolate_refiner_session
        and not st.win.origin_drifted
    )
    if general_history_eligible:
        assert general_history is not None
        gh_chunks, gh_eviction_epoch = general_history.snapshot_with_epoch(
            process=st.win.process,
            bundle_id=st.win.bundle_id,
        )
        gh_cache_key = general_history.resolve_cache_key(
            process=st.win.process,
            bundle_id=st.win.bundle_id,
        )
    recalled_vocabulary = ""
    if will_run_stage2 and st.stage2_overflow_entries and st.asr_res.text:
        recalled_vocabulary = recall_stage2_overflow_vocabulary_hints(
            st.asr_res.text, st.stage2_overflow_entries
        )
    recent_items: tuple[RecentUtterance, ...] = ()
    if (
        will_run_stage2
        and inline_commands_enabled
        and recent_utterances is not None
        and st.asr_res.text
    ):
        scope_key = _resolve_recent_utterance_scope_key(st, history_gen=recent_utterances_gen)
        if scope_key:
            recent_items = recent_utterances.query(
                mode=st.eff_mode,
                scope_key=scope_key,
            )
    refine_kw = _build_refine_kwargs(
        st,
        tracker=tracker,
        is_cancelled=is_cancelled,
        cancel_token=cancel_token,
        isolate_refiner_session=isolate_refiner_session,
        recalled_vocabulary=recalled_vocabulary,
        general_history_chunks=gh_chunks,
        general_history_cache_key=gh_cache_key,
        general_history_eviction_epoch=gh_eviction_epoch,
        general_history_enabled=general_history_eligible,
        recent_utterances=recent_items,
        oauth_pinned_profile=oauth_pinned_profile,
        oauth_expected_account_sub=oauth_expected_account_sub,
        supports_oauth_account_pin=bool(getattr(refiner, "_supports_oauth_account_pin", False)),
        allow_fast=allow_fast,
        supports_allow_fast=bool(getattr(refiner, "_supports_allow_fast", False)),
    )
    ref_res = refiner.refine(st.asr_res, **refine_kw)
    st.ref_res = ref_res
    _raise_if_cancelled(
        cancel_token, cancel_check=is_cancelled, cancel_reason_fn=cancel_reason_fn
    )
    if ref_res is not None and ref_res.used_fallback in (*_HARD_CANCEL_REASONS, "superseded"):
        raise OperationCancelled(ref_res.used_fallback)
    return ref_res


def run_pipeline_once(
    raw_wav: bytes | str | Path,
    *,
    cfg: Config,
    creds: ProviderCredentials | None = None,
    tracker: SessionTracker | None = None,
    asr_provider: BaseAsrProvider | None = None,
    refiner: BaseRefiner | None = None,
    platform: Any = None,
    origin_window: ForegroundWindow | None = None,
    window_title_override: str | None = None,
    audio_source: str = "file",
    seq_id: int = 1,
    dry_run: bool = False,
    clipboard_only: bool = False,
    is_current_seq: Callable[[int], bool] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
    deliver_fn: Callable[[str, ForegroundWindow], PasteOutcome] | None = None,
    deliver_text_fn: Callable[..., PasteOutcome] | None = None,
    on_stage: Callable[[str], None] | None = None,
    runtime_dir: Path | None = None,
    max_chunk_sec: float | None = None,
    env: Mapping[str, str] | None = None,
    archive_sink: Callable[[threading.Thread], None] | None = None,
    mode: str = "auto",
    queue_wait_ms: int = 0,
    known_cwds_override: Sequence[str] | None = None,
    isolate_refiner_session: bool = False,
    origin_probe: _OriginWindowProbe | None = None,
    build_id: str | None = None,
    resolved_asr_provider: str | None = None,
    resolved_refiner_provider: str | None = None,
    recent_utterances: RecentUtteranceBuffer | None = None,
    allow_fast: bool = True,
) -> PipelineResult:
    eff_env = os.environ if env is None else env
    eff_creds = creds or resolve_credentials(cfg, eff_env)
    owns_tracker = tracker is None
    eff_tracker = tracker or SessionTracker(
        env=eff_env,
        runtime_dir=runtime_dir,
        remote_cfg=cfg.remote,
        context_max_chars=cfg.refiner.context_max_chars,
        cold_start_fallback=cfg.refiner.cold_start_fallback,
    )
    owns_asr = asr_provider is None
    eff_asr = asr_provider or create_asr_provider(
        cfg,
        eff_creds,
        env=eff_env,
        runtime_dir=runtime_dir,
        resolved_provider=resolved_asr_provider,
    )
    owns_refiner = refiner is None
    if refiner is not None:
        eff_refiner = refiner
    elif _is_local_cli_single_hop_asr(cfg, eff_asr):
        eff_refiner = NoopRefiner()
    else:
        eff_refiner = create_refiner(
            cfg,
            eff_creds,
            env=env,
            runtime_dir=runtime_dir,
            resolved_provider=resolved_refiner_provider,
        )
    can_save_failed = runtime_dir is not None and audio_source not in ("file", "selftest_wav", "retry")
    local_archive_threads: list[threading.Thread] = []
    once_archive_stop_evt = threading.Event() if archive_sink is None else None
    stashed_once = False
    stashed_path = ""
    cancel_check = _make_cancel_check(seq_id, is_current_seq, is_cancelled, cancel_token)
    now_ts = time.time()
    st = _Stage1State(
        t_total0=time.monotonic(),
        queue_wait_ms=queue_wait_ms,
        win=origin_window or ForegroundWindow(),
        utterance_id=generate_utterance_id(now_ts),
        record_ts=now_ts,
        record_ts_iso=format_local_iso_ts(now_ts),
    )

    def _cancel_reason() -> str:
        if cancel_token is not None and cancel_token.is_cancelled():
            return cancel_token.reason or "cancelled"
        if cancel_check is not None and cancel_check():
            if cancel_token is not None and cancel_token.is_cancelled():
                return cancel_token.reason or "cancelled"
            return "superseded"
        return ""

    def _stash_failed() -> str:
        nonlocal stashed_once, stashed_path
        if stashed_once:
            return stashed_path
        stashed_once = True
        if audio_source == "retry":
            stashed_path = _existing_recoverable_retry_audio(raw_wav, runtime_dir)
            return stashed_path
        if not can_save_failed or runtime_dir is None or st.gate is None or not st.gate.passed or not st.gate.wav_bytes:
            return ""
        saved = save_failed_audio(
            st.gate.wav_bytes,
            runtime_dir,
            duration_sec=st.gate.duration_sec,
            label=_derive_failed_label(st.snap, st.win, st.workspace_cwd),
        )
        stashed_path = str(saved) if saved is not None else ""
        return stashed_path

    def _stash_for_cancel(reason: str) -> str:
        if reason == "shutdown" or st.gate is None or not st.gate.passed:
            return ""
        if reason == "cancelled" or st.gate.duration_sec >= 15.0:
            return _stash_failed()
        return ""

    def _cancel_res(
        reason: str,
        *,
        draft: str = "",
        refined: RefinerResult | None = None,
        deliver_ms: int = 0,
    ) -> PipelineResult:
        out_txt = "" if reason in _HARD_CANCEL_REASONS else draft
        return _make_pipeline_result(
            seq_id,
            audio_source,
            st,
            final_text=out_txt,
            skipped_reason=reason,
            refined=refined,
            deliver_ms=deliver_ms,
            saved_audio=_stash_for_cancel(reason),
        )

    eff_sink = archive_sink if archive_sink is not None else local_archive_threads.append
    in_delivery = False
    try:
        try:
            _execute_stage1(
                st,
                raw_wav,
                cfg=cfg,
                env=eff_env,
                tracker=eff_tracker,
                eff_asr=eff_asr,
                eff_refiner=eff_refiner,
                platform=platform,
                origin_window=origin_window,
                window_title_override=window_title_override,
                audio_source=audio_source,
                explicit_mode=mode,
                seq_id=seq_id,
                max_chunk_sec=max_chunk_sec,
                is_current_seq=is_current_seq,
                is_cancelled=is_cancelled,
                cancel_token=cancel_token,
                cancel_check=cancel_check,
                cancel_reason_fn=_cancel_reason,
                archive_sink=eff_sink,
                known_cwds_override=known_cwds_override,
                origin_probe=origin_probe,
                general_history=None,
                isolate_session=isolate_refiner_session,
                allow_fast=(allow_fast is True and audio_source not in ("selftest_wav", "probe_route")),
            )
            if st.skipped_reason:
                sr = st.skipped_reason
                return _make_pipeline_result(
                    seq_id,
                    audio_source,
                    st,
                    skipped_reason=sr,
                    saved_audio=(_stash_failed() if sr == "empty_asr" else ""),
                )

            assert st.asr_res is not None
            will_refine = _will_run_stage2_refiner(cfg, eff_refiner, st.asr_res)
            if will_refine and on_stage is not None:
                on_stage("refining")
            is_probe_or_selftest = audio_source in ("selftest_wav", "probe_route")
            inline_hw_dry_run = bool(dry_run or is_probe_or_selftest)
            ref_res = _execute_stage2_refine(
                st,
                refiner=eff_refiner,
                tracker=eff_tracker,
                is_cancelled=cancel_check,
                cancel_token=cancel_token,
                cancel_reason_fn=_cancel_reason,
                isolate_refiner_session=isolate_refiner_session,
                will_run_stage2=will_refine,
                recent_utterances=(None if inline_hw_dry_run else recent_utterances),
                inline_commands_enabled=bool(cfg.hotwords.inline_commands),
                allow_fast=(allow_fast is True and not is_probe_or_selftest),
            )
            eff_redact_str = lambda s: redact_secrets(
                s, eff_env, cfg=cfg, extra_secrets=eff_creds.all_secret_values()
            )
            eff_ui_lang = _resolve_effective_ui_language(cfg, env=eff_env, platform=platform)
            inline_hw = ref_res.inline_hotwords if ref_res is not None else None
            if _is_pure_inline_hotword_command(ref_res):
                if cancel_token is not None and not cancel_token.try_commit():
                    raise OperationCancelled(cancel_token.reason or "cancelled")
                if st.asr_missed_chunks > 0:
                    st.inline_hotwords_apply = None
                    saved_p = _stash_failed()
                    return _make_pipeline_result(
                        seq_id,
                        audio_source,
                        st,
                        skipped_reason="partial_asr",
                        refined=ref_res,
                        saved_audio=saved_p,
                    )
                apply_res = _apply_inline_hotwords_outcome(
                    inline_hw,
                    env=eff_env,
                    dry_run=inline_hw_dry_run,
                    draft=st.asr_res.text,
                    redact_fn=eff_redact_str,
                    lang=eff_ui_lang,
                )
                st.inline_hotwords_apply = apply_res
                if (
                    recent_utterances is not None
                    and (clear_scope := _changed_inline_scope(st, apply_res))
                ):
                    recent_utterances.clear_scope(clear_scope)
                res_cmd = _make_pipeline_result(
                    seq_id,
                    audio_source,
                    st,
                    ok=True,
                    refined=ref_res,
                    inline_hotwords_apply=apply_res,
                )
                _maybe_spawn_utterance_archive(
                    cfg=cfg,
                    env=eff_env,
                    raw_wav=raw_wav,
                    st=st,
                    res=res_cmd,
                    audio_source=audio_source,
                    archive_sink=eff_sink,
                    creds=eff_creds,
                    stop_evt=once_archive_stop_evt,
                    transcode_timeout_sec=(
                        ONCE_ARCHIVE_TRANSCODE_BUDGET_SEC if archive_sink is None else None
                    ),
                    shutdown_grace_sec=(0.0 if archive_sink is None else None),
                    version=__version__,
                    build_id=build_id,
                )
                return res_cmd
            cand_text = (ref_res.text.strip() if ref_res else "") or st.asr_res.text.strip()

            deliver_ms = 0
            if dry_run or (platform is None and deliver_fn is None):
                if cancel_token is not None and not cancel_token.try_commit():
                    raise OperationCancelled(cancel_token.reason or "cancelled")
                paste_out = None
            elif deliver_fn is not None:
                if cancel_check is not None and cancel_check():
                    raise OperationCancelled(_cancel_reason() or "cancelled")
                verifier = _make_desktop_same_window_verifier(
                    st, tracker=eff_tracker, env=eff_env
                )
                deliver_win = (
                    _apply_fallback_same_window_verifier(
                        st.win, platform=platform, verifier=verifier
                    )
                    if (verifier is not None and platform is not None)
                    else st.win
                )
                if (cancel_check is not None and cancel_check()) or (
                    cancel_token is not None and not cancel_token.try_commit()
                ):
                    raise OperationCancelled(_cancel_reason() or "cancelled")
                t_deliv0 = time.monotonic()
                in_delivery = True
                paste_out = deliver_fn(cand_text, deliver_win)
                in_delivery = False
                deliver_ms = _elapsed_ms(t_deliv0)
                st.deliver_ms = deliver_ms
            else:
                verifier = _make_desktop_same_window_verifier(
                    st, tracker=eff_tracker, env=eff_env
                )
                deliver_win = st.win
                target_deliv_fn = deliver_text_fn or platform.deliver_text
                t_deliv0 = time.monotonic()
                in_delivery = True
                deliv_kw: dict[str, Any] = {
                    "seq_id": seq_id,
                    "target_hwnd": deliver_win.hwnd,
                    "origin_window": deliver_win,
                    "is_cancelled": cancel_check,
                    "before_commit": (cancel_token.try_commit if cancel_token is not None else None),
                    "same_window_verifier": verifier,
                }
                if clipboard_only:
                    deliv_kw["clipboard_only"] = True
                    deliv_kw["suppress_beep"] = True
                paste_out = target_deliv_fn(cand_text, **deliv_kw)
                in_delivery = False
                deliver_ms = _elapsed_ms(t_deliv0)
                st.deliver_ms = deliver_ms

            if paste_out is not None and paste_out.reason == "cancelled":
                raise OperationCancelled(_cancel_reason() or "cancelled")
            if cancel_token is not None:
                cancel_token.try_commit()
            apply_res = _apply_inline_hotwords_outcome(
                _inline_after_delivery(inline_hw, st.asr_missed_chunks),
                env=eff_env,
                dry_run=inline_hw_dry_run,
                draft=st.asr_res.text,
                redact_fn=eff_redact_str,
                lang=eff_ui_lang,
            )
            st.inline_hotwords_apply = apply_res
            if (
                recent_utterances is not None
                and (clear_scope := _changed_inline_scope(st, apply_res))
            ):
                recent_utterances.clear_scope(clear_scope)
            delivery_failed = paste_out is not None and not paste_out.pasted and not paste_out.clipboard
            saved_p = _stash_failed() if (delivery_failed or st.asr_missed_chunks > 0) else ""
            eff_skip = (
                (
                    paste_out.reason
                    if (paste_out is not None and paste_out.reason and paste_out.reason != "ok")
                    else "paste_failed"
                )
                if delivery_failed
                else ""
            )
            res_done = _make_pipeline_result(
                seq_id,
                audio_source,
                st,
                ok=(not delivery_failed),
                final_text=cand_text,
                skipped_reason=eff_skip,
                refined=ref_res,
                paste=paste_out,
                deliver_ms=deliver_ms,
                saved_audio=saved_p,
                inline_hotwords_apply=apply_res,
            )
            if (
                recent_utterances is not None
                and cfg.hotwords.inline_commands
                and not dry_run
                and _is_recent_candidate(res_done)
            ):
                if rec_scope := _resolve_recent_utterance_scope_key(st):
                    recent_utterances.record(
                        st.asr_res.text.strip(),
                        cand_text,
                        mode=st.eff_mode,
                        scope_key=rec_scope,
                        redact_fn=eff_redact_str,
                    )
            if not delivery_failed:
                _maybe_spawn_utterance_archive(
                    cfg=cfg,
                    env=eff_env,
                    raw_wav=raw_wav,
                    st=st,
                    res=res_done,
                    audio_source=audio_source,
                    archive_sink=eff_sink,
                    creds=eff_creds,
                    stop_evt=once_archive_stop_evt,
                    transcode_timeout_sec=(
                        ONCE_ARCHIVE_TRANSCODE_BUDGET_SEC if archive_sink is None else None
                    ),
                    shutdown_grace_sec=(0.0 if archive_sink is None else None),
                    version=__version__,
                    build_id=build_id,
                )
            return res_done
        except OperationCancelled as cancel_exc:
            rsn = cancel_exc.reason or _cancel_reason() or "cancelled"
            cand_draft = (
                ""
                if _is_pure_inline_hotword_command(st.ref_res)
                else (
                    (st.ref_res.text.strip() if st.ref_res else "")
                    or (st.asr_res.text.strip() if st.asr_res else "")
                )
            )
            return _cancel_res(
                rsn,
                draft=cand_draft,
                refined=st.ref_res,
                deliver_ms=st.deliver_ms,
            )
        except Exception as exc:
            if (c_rsn := _cancel_reason()) in _HARD_CANCEL_REASONS:
                return _cancel_res(c_rsn)
            saved_p = _stash_failed()
            ds_err = "undelivered_recoverable" if saved_p else "undelivered_unrecoverable"
            try:
                setattr(exc, "_delivery_status", ds_err)
                if saved_p:
                    setattr(exc, "_saved_audio_path", saved_p)
                if st.asr_chunks > 1:
                    setattr(exc, "_asr_chunks", st.asr_chunks)
                    if st.asr_chunk_secs:
                        setattr(exc, "_asr_chunk_secs", st.asr_chunk_secs)
                if st.asr_chunk_ms:
                    setattr(exc, "_asr_chunk_ms", st.asr_chunk_ms)
                eff_retries_err = max(
                    int(st.asr_retries or 0),
                    int(st.asr_res.retries) if st.asr_res else 0,
                    int(getattr(exc, "_asr_retries", 0) or 0),
                    int(getattr(exc, "retries_used", 0) or 0),
                )
                if eff_retries_err > 0:
                    setattr(exc, "_asr_retries", eff_retries_err)
                eff_reasons_err = cap_asr_retry_reasons(
                    (st.asr_res.retry_reasons if st.asr_res and st.asr_res.retry_reasons else ())
                    or st.asr_retry_reasons
                    or getattr(exc, "_asr_retry_reasons", ())
                    or getattr(exc, "retry_reasons", ())
                )
                if eff_reasons_err:
                    setattr(exc, "_asr_retry_reasons", eff_reasons_err)
                if in_delivery:
                    setattr(exc, "_skipped_reason", "delivery_error")
                    setattr(exc, "_paste_reason", "delivery_error")
            except Exception:
                pass
            raise
    finally:
        if owns_refiner:
            eff_refiner.close()
        if owns_asr:
            close_asr = getattr(eff_asr, "close", None)
            if callable(close_asr):
                close_asr()
        if owns_tracker and (tr_cl := getattr(eff_tracker, "close", None)) is not None:
            tr_cl()
        if local_archive_threads:
            if cancel_token is not None:
                def _abort_once_archive() -> None:
                    if once_archive_stop_evt is not None:
                        once_archive_stop_evt.set()

                with cancel_token.on_cancel(_abort_once_archive):
                    wait_recording_archives(
                        local_archive_threads,
                        timeout_sec=ONCE_ARCHIVE_WAIT_SAFETY_SEC,
                        cancel_token=cancel_token,
                    )
            else:
                wait_recording_archives(
                    local_archive_threads,
                    timeout_sec=ONCE_ARCHIVE_WAIT_SAFETY_SEC,
                )


def make_isolated_probe_tracker(tracker: Any) -> tuple[Any, bool]:
    """Clone a ``SessionTracker`` with non-multiplexed SSH probing so selftests stay isolated."""
    if not isinstance(tracker, SessionTracker):
        return tracker, False
    probe_rm = RemoteSshManager(
        tracker.remote_cfg,
        env=tracker.env,
        runtime_dir=tracker.runtime_dir,
        enable_multiplexing=False,
    )
    probe_tr = SessionTracker(
        home_dir=tracker.home,
        runtime_dir=tracker.runtime_dir,
        proc_root=tracker.proc_root,
        env=tracker.env,
        tmux_socket=tracker._tmux_socket or None,
        tmux_socket_name=tracker._tmux_socket_name or None,
        tmux_probe_fn=tracker._tmux_probe_fn,
        remote_cfg=tracker.remote_cfg,
        local_hostnames=tracker._custom_local_hostnames,
        remote_manager=probe_rm,
        context_max_chars=tracker.context_max_chars,
        cold_start_fallback=tracker.cold_start_fallback,
    )
    return probe_tr, True


def run_probe_route_request(
    req: Mapping[str, Any],
    *,
    cfg: Config,
    env: Mapping[str, str],
    probe_tracker: Any,
    platform: Any,
    known_cwds_snap: Sequence[str],
    cancel_fn: Callable[[], bool],
    cancel_token: CancelToken | None = None,
) -> dict[str, Any]:
    """Execute ``probe_route`` routing & context inspection without mutating live daemon state."""
    origin_win = _resolve_control_origin_window(req)
    t0 = time.monotonic()
    st = _Stage1State(t_total0=t0, win=origin_win or ForegroundWindow())
    try:
        asr_ctx = _resolve_stage1_context(
            st,
            cfg=cfg,
            env=env,
            tracker=probe_tracker,
            platform=platform,
            origin_window=origin_win,
            window_title_override=None,
            audio_source="probe_route",
            explicit_mode=str(req.get("mode") or "auto"),
            cancel_check=cancel_fn,
            cancel_token=cancel_token,
            attach_single_hop=False,
            known_cwds_override=known_cwds_snap,
        )
    except OperationCancelled as cancel_exc:
        rsn = cancel_exc.reason or "shutdown"
        err = "daemon stopping" if rsn in ("shutdown", "superseded") else rsn
        return {"ok": False, "error": err}
    if st.eff_mode == "general":
        ctx_blocks: list[str] = []
    else:
        ctx_blocks, _ = build_refiner_context_chunks(
            cfg,
            session_key=_snap_state_key(st.snap),
            tracker=probe_tracker if (st.snap is not None or st.workspace_cwd) else None,
            fallback_context=st.asr_ctx_dialog,
            workspace_cwd=st.workspace_cwd,
            unbound_prior_chunk=st.unbound_prior_chunk,
            allow_prior=(st.snap.cold_start_prior_eligible if st.snap is not None else None),
        )
        if any(b.startswith("<prior_session_reference") for b in ctx_blocks):
            st.ctx_fallback = "prior_session"
    eff_cwd = (
        st.snap.match.cwd
        if (st.snap is not None and st.snap.match.cwd)
        else ""
    ) or st.workspace_cwd
    return {
        "ok": True,
        "window_category": st.window_category,
        "mode": st.eff_mode,
        "should_sync": bool(st.should_sync),
        "hotword_count": len(asr_ctx.hotwords),
        "personal_hotword_count": len(asr_ctx.personal_hotwords),
        "session_key_masked": _mask_session_key(st.snap),
        "matched_by": _sanitize_matched_by(st.snap),
        "remote_vetoed": bool(st.remote_vetoed),
        "workspace_name": _workspace_basename(eff_cwd),
        "ctx_chars": sum(len(b) for b in ctx_blocks),
        "ctx_chunks": len(ctx_blocks),
        "ctx_fallback": st.ctx_fallback,
        "sync_ms": _elapsed_ms(t0),
    }


def validate_selftest_wav_request(
    req: Mapping[str, Any],
    *,
    platform: Any,
    deadline: float | None = None,
) -> tuple[Path | None, ForegroundWindow | None, bool, float | None, str]:
    """Validate ``selftest_wav`` parameters and pin live foreground window when requested."""
    eff_deadline = deadline
    if eff_deadline is None:
        try:
            parsed_timeout = _parse_optional_timeout_sec(req.get("timeout_sec"))
        except ValueError as exc:
            return None, None, False, None, str(exc)
        if parsed_timeout is not None:
            eff_deadline = time.monotonic() + parsed_timeout
    raw_deliver = req.get("deliver", False)
    if not isinstance(raw_deliver, bool):
        return None, None, False, None, "deliver must be a boolean"
    deliver = raw_deliver
    if deliver and (req.get("use_live_window") is not True or _has_window_fields(req)):
        return (
            None,
            None,
            False,
            None,
            "deliver requires use_live_window=true without window overrides",
        )
    raw_wav_path = str(req.get("wav_path") or "").strip()
    wav_path = Path(raw_wav_path).expanduser() if raw_wav_path else None
    if wav_path is None or not wav_path.is_file():
        return None, None, False, None, f"wav_path not found: {raw_wav_path}"
    origin_win = _resolve_control_origin_window(req)
    if origin_win is None:
        origin_win = (
            platform.get_foreground_window() if platform is not None else ForegroundWindow()
        )
        if deliver and (
            not origin_win.hwnd
            and not (origin_win.process or "").strip()
            and not (origin_win.bundle_id or "").strip()
        ):
            return None, None, False, None, "no live foreground window"
    return wav_path, origin_win, deliver, eff_deadline, ""


def format_selftest_wav_response(
    cur_seq: int, res: PipelineResult, summary: Mapping[str, Any]
) -> dict[str, Any]:
    """Build the control response dictionary for a completed ``selftest_wav`` run."""
    eff_cwd = (
        res.session.match.cwd
        if (res.session is not None and res.session.match.cwd)
        else ""
    ) or res.workspace_cwd
    routing = {
        "mode": res.mode,
        "session_key_masked": _mask_session_key(res.session),
        "ctx_chars": int(res.ctx_chars),
        "ctx_chunks": int(res.ctx_chunks),
        "ctx_fallback": res.ctx_fallback,
        "workspace_name": _workspace_basename(eff_cwd),
    }
    return {
        "ok": res.ok,
        "seq_id": cur_seq,
        "skipped_reason": res.skipped_reason,
        "asr_text": res.asr.text if res.asr else "",
        "final_text": res.final_text,
        "pasted": bool(summary["pasted"]),
        "clipboard": bool(summary["clipboard"]),
        "paste_reason": str(summary["paste_reason"]),
        "delivery_status": str(summary["delivery_status"]),
        "draft_backfilled": bool(res.refined.draft_backfilled) if res.refined is not None else False,
        "summary": dict(summary),
        "routing": routing,
    }


def classify_skipped_commit_hud(
    skipped_reason: str,
    *,
    recorder_lost: bool,
    saved_audio: str,
) -> tuple[str, int, str, str]:
    """Return ``(effective_skipped_reason, hud_state, hud_duration_ms, beep_kind)``."""
    hud_st, hud_dur_ms, beep_k = "", 0, ""
    eff_sr = skipped_reason
    if skipped_reason in ("too_short", "silence", "empty_audio"):
        if recorder_lost:
            hud_st, hud_dur_ms, beep_k = "mic_disconnected", 0, ""
            eff_sr = "mic_disconnected"
        else:
            # Preserve eff_sr ("too_short" vs "silence"/"empty_audio") so daemon HUD renders
            # distinct copy for too_short while reusing the shared "empty" visual state.
            hud_st, beep_k = "empty", "error"
    elif skipped_reason == "mic_no_stream":
        if recorder_lost:
            hud_st, hud_dur_ms, beep_k = "mic_disconnected", 0, ""
            eff_sr = "mic_disconnected"
        else:
            hud_st, beep_k = "mic_no_stream", "error"
    elif skipped_reason == "empty_asr":
        if recorder_lost:
            hud_st, hud_dur_ms, beep_k = "mic_disconnected", 0, ""
            eff_sr = "mic_disconnected"
        else:
            hud_st = "asr_empty_retry" if saved_audio else "asr_empty"
            beep_k = "error"
    elif skipped_reason != "superseded":
        hud_st, beep_k = "error", "error"
    if recorder_lost and beep_k == "error":
        beep_k = ""
    return eff_sr, hud_st, hud_dur_ms, beep_k


def classify_delivered_commit_hud(
    paste_out: PasteOutcome | None,
    *,
    asr_missed_chunks: int,
    recorder_lost: bool,
    saved_audio: str,
    refiner_fallback: str = "",
) -> tuple[bool, str, str, str]:
    """Return ``(delivery_failed, eff_skipped_reason, hud_state, beep_kind)``."""
    delivery_failed = paste_out is not None and not paste_out.pasted and not paste_out.clipboard
    copied_only = bool(paste_out and not paste_out.pasted and paste_out.clipboard)
    eff_skip = (
        (
            paste_out.reason
            if (paste_out is not None and paste_out.reason and paste_out.reason != "ok")
            else "paste_failed"
        )
        if delivery_failed
        else ""
    )
    beep_k = ""
    if delivery_failed:
        hud_st = "paste_failed_retry" if saved_audio else "paste_failed"
        beep_k = "" if recorder_lost else "error"
    elif asr_missed_chunks > 0:
        if copied_only:
            hud_st = "partial_asr_copied" if saved_audio else "partial_asr_copied_unsaved"
        else:
            hud_st = "partial_asr" if saved_audio else "partial_asr_unsaved"
    elif refiner_fallback == "asr_draft":
        hud_st = "refiner_fallback"
    elif copied_only:
        hud_st = "copied"
    else:
        hud_st = "done"
    return delivery_failed, eff_skip, hud_st, beep_k


def _has_window_identity(win: ForegroundWindow | None) -> bool:
    return win is not None and bool(
        win.hwnd > 0
        or win.process
        or win.bundle_id
        or win.title
        or win.surface_id
        or win.tty
        or win.tmux_pane
    )


class _OriginWindowProbe:
    """Cancellable background foreground-window resolver started alongside recording start."""

    __slots__ = (
        "_platform",
        "_trigger_win",
        "_resolver",
        "_cancel_token",
        "_immediate",
        "_box",
        "_err",
        "_done",
        "_spawn_failed",
        "_grokbot_home",
        "_grokbot_env",
        "_grokbot_selection",
        "_grokbot_checked",
    )

    def __init__(
        self,
        platform: Any,
        trigger_win: ForegroundWindow | None,
        seq_id: int,
        *,
        cancel_token: CancelToken | None = None,
        on_resolved: Callable[[ForegroundWindow], None] | None = None,
        grokbot_home: Path | None = None,
        grokbot_env: Mapping[str, str] | None = None,
        initial_grokbot_selection: GrokbotSelection | None = None,
        initial_grokbot_checked: bool = False,
    ) -> None:
        self._platform = platform
        self._trigger_win = trigger_win
        self._resolver = getattr(platform, "resolve_foreground_window", None)
        self._cancel_token: CancelToken = cancel_token if cancel_token is not None else CancelToken()
        self._immediate: ForegroundWindow | None = None
        self._box: list[ForegroundWindow | None] = [None]
        self._err: list[BaseException | None] = [None]
        self._done: threading.Event | None = None
        self._spawn_failed = False
        self._grokbot_home = grokbot_home
        self._grokbot_env = grokbot_env
        self._grokbot_selection: GrokbotSelection | None = initial_grokbot_selection
        self._grokbot_checked: bool = bool(initial_grokbot_checked)

        if trigger_win is not None and trigger_win.origin_drifted:
            self._grokbot_selection = None
            self._grokbot_checked = False
            self._immediate = trigger_win
            return
        has_resolver = callable(self._resolver)
        if not has_resolver and _has_window_identity(trigger_win):
            assert trigger_win is not None
            imm = self._apply_conflict_check(trigger_win)
            self._capture_grokbot_origin(imm)
            self._immediate = imm
            return

        done_evt = threading.Event()
        self._done = done_evt
        res_fn = self._resolver if has_resolver else None

        def _bg() -> None:
            final_win: ForegroundWindow | None = None
            try:
                if self._cancel_token.is_cancelled():
                    return
                # Explicit opt-in attribute (`is True`, safe against MagicMock truthiness) avoids
                # passing `cancel_token` to platforms or test doubles without that signature.
                if res_fn is not None:
                    if getattr(res_fn, "_accepts_cancel_token", False) is True:
                        sampled = res_fn(trigger_win, cancel_token=self._cancel_token)
                    else:
                        sampled = res_fn(trigger_win)
                    final_win = self._finalize_sampled(sampled, require_identity=True)
                else:
                    get_fg = self._platform.get_foreground_window
                    if getattr(get_fg, "_accepts_cancel_token", False) is True:
                        sampled = get_fg(cancel_token=self._cancel_token)
                    else:
                        sampled = get_fg()
                    final_win = self._finalize_sampled(sampled, require_identity=False)
                self._capture_grokbot_origin(final_win)
                self._box[0] = final_win
            except BaseException as exc:
                self._err[0] = exc
            finally:
                done_evt.set()
            if (
                final_win is not None
                and on_resolved is not None
                and not self._cancel_token.is_cancelled()
            ):
                try:
                    on_resolved(final_win)
                except Exception:
                    pass

        try:
            threading.Thread(target=_bg, name=f"avi-origin-{seq_id}", daemon=True).start()
        except Exception:
            self._done = None
            self._spawn_failed = True

    def _capture_grokbot_origin(self, final_win: ForegroundWindow) -> None:
        if final_win.origin_drifted or not is_grokbot_desktop_window(final_win):
            self._grokbot_selection = None
            self._grokbot_checked = False
            return
        if not self._grokbot_checked:
            self._grokbot_selection = read_grokbot_selection(
                home=self._grokbot_home,
                env=self._grokbot_env,
            )
            self._grokbot_checked = True

    @property
    def grokbot_selection(self) -> GrokbotSelection | None:
        return self._grokbot_selection

    @property
    def grokbot_checked(self) -> bool:
        return self._grokbot_checked

    def _drifted_fallback(self) -> ForegroundWindow:
        tw = self._trigger_win
        return replace(tw, origin_drifted=True) if tw is not None else ForegroundWindow(origin_drifted=True)

    def _apply_conflict_check(self, win_now: ForegroundWindow) -> ForegroundWindow:
        tw = self._trigger_win
        if tw is not None and not win_now.origin_drifted:
            conflict_fn = getattr(self._platform, "origin_resolution_conflicted", None)
            if callable(conflict_fn):
                if conflict_fn(tw, win_now):
                    return replace(tw, origin_drifted=True)
            elif (
                (tw.hwnd > 0 and win_now.hwnd > 0 and tw.hwnd != win_now.hwnd)
                or (tw.bundle_id and win_now.bundle_id and tw.bundle_id.lower() != win_now.bundle_id.lower())
                or (
                    not (tw.bundle_id and win_now.bundle_id)
                    and tw.process
                    and win_now.process
                    and tw.process.lower() != win_now.process.lower()
                )
                or (tw.surface_id and win_now.surface_id and tw.surface_id != win_now.surface_id)
                or (tw.tmux_pane and (not win_now.tmux_pane or tw.tmux_pane != win_now.tmux_pane))
            ):
                return replace(tw, origin_drifted=True)
        return win_now

    def _finalize_sampled(
        self, sampled: ForegroundWindow | None, *, require_identity: bool
    ) -> ForegroundWindow:
        if sampled is None:
            return self._drifted_fallback()
        if require_identity and not _has_window_identity(sampled):
            return self._drifted_fallback()
        return self._apply_conflict_check(sampled)

    @property
    def is_ready(self) -> bool:
        return self._immediate is not None or self._spawn_failed or (self._done is not None and self._done.is_set())

    def peek(self) -> ForegroundWindow | None:
        if self._immediate is not None:
            return self._immediate
        if self._spawn_failed:
            return self._drifted_fallback()
        if self._done is not None and self._done.is_set():
            return self._box[0] if self._err[0] is None and self._box[0] is not None else self._drifted_fallback()
        return None

    def cancel(self, reason: str = "cancelled") -> None:
        self._cancel_token.cancel(reason)

    def resolve(
        self, timeout_sec: float, *, cancel_token: CancelToken | None = None
    ) -> ForegroundWindow:
        if self._immediate is not None:
            return self._immediate
        if self._spawn_failed:
            return self._drifted_fallback()
        done = self._done
        if done is None:
            return self._drifted_fallback()
        if not done.is_set():
            eff_tok = cancel_token if cancel_token is not None else self._cancel_token
            if eff_tok is not self._cancel_token:
                hid = eff_tok.register_abort(lambda: self._cancel_token.cancel(eff_tok.reason or "cancelled"))
                try:
                    finished = wait_event(done, timeout=timeout_sec, cancel_token=eff_tok)
                finally:
                    eff_tok.unregister_abort(hid)
            else:
                finished = wait_event(done, timeout=timeout_sec, cancel_token=eff_tok)
            if not finished:
                reason = (eff_tok.reason or "cancelled") if eff_tok.is_cancelled() else "timeout"
                self.cancel(reason)
                return self._drifted_fallback()
        if self._err[0] is not None or self._box[0] is None:
            return self._drifted_fallback()
        return self._box[0]


def classify_capture_error(
    exc: Exception, redact_fn: Callable[[Exception], str], *, lang: str = "en"
) -> tuple[str, str, str, int, str]:
    """Return ``(redacted_error, skipped_reason, hud_state, hud_duration_ms, hud_text)`` for capture failures."""
    err = redact_fn(exc)
    is_mic_err = isinstance(exc, (NoMicrophoneError, MicrophoneUnavailableError))
    err_reason = str(getattr(exc, "reason_code", "no_mic")) if is_mic_err else ""
    err_hud_state = str(getattr(exc, "hud_state", "no_mic")) if is_mic_err else "capture_failed"
    err_hud_dur = 0
    err_hud_text = (
        format_asr_error_hud_text(err, saved_for_retry=False, lang=lang)
        if (not is_mic_err and "ffmpeg binary not found" in err.lower())
        else ""
    )
    return err, err_reason, err_hud_state, err_hud_dur, err_hud_text


def finalize_commit_slot_outcome(
    *,
    task: Any,
    st: _Stage1State,
    slot_exc: Exception | None,
    stage2_ref_res: RefinerResult | None,
    stop_evt: threading.Event,
    platform: Any,
    tracker: Any,
    env: Mapping[str, str],
    asr_provider: Any,
    refiner: Any,
    redact_fn: Callable[[Exception], str],
    summarize_fn: Callable[[PipelineResult], dict[str, Any]],
    stash_fn: Callable[[], str],
    deliver_fn: Callable[[Any, str, ForegroundWindow, Callable[[ForegroundWindow], bool] | None], PasteOutcome],
    on_archive_ready: Callable[[PipelineResult], None] | None = None,
    general_history: GeneralHistoryStore | None = None,
    refiner_provider: str = "",
    redact_text_fn: Callable[[str], str] | None = None,
    can_commit_history_fn: Callable[[], bool] | None = None,
    on_history_committed: Callable[[], None] | None = None,
    recent_utterances: RecentUtteranceBuffer | None = None,
    inline_commands_enabled: bool = False,
    recent_utterances_gen: int = 0,
    can_record_recent_fn: Callable[[], bool] | None = None,
    on_delivery_recorded: Callable[[PipelineResult], bool] | None = None,
    ui_lang: str = "zh",
) -> tuple[dict[str, Any], str, int, str] | None:
    """Finalize one completed commit slot into ``(summary, hud_state, hud_duration_ms, beep_kind)``."""
    hud_st, hud_dur_ms, beep_k = "", 0, ""

    def _cancelled_outcome(cancel_reason: str = "") -> tuple[dict[str, Any], str, int, str] | None:
        if (
            stop_evt.is_set()
            or task.cancel_token.reason == "shutdown"
            or st.skipped_reason == "shutdown"
            or cancel_reason == "shutdown"
        ):
            return None
        saved_p = stash_fn()
        res_c = _make_pipeline_result(
            task.seq_id,
            task.audio_source,
            st,
            skipped_reason="cancelled",
            refined=(stage2_ref_res if stage2_ref_res is not None else st.ref_res),
            saved_audio=saved_p,
        )
        return summarize_fn(res_c), "", 0, ""

    if (
        stop_evt.is_set()
        or task.cancel_token.is_cancelled()
        or st.skipped_reason in ("cancelled", "shutdown")
    ):
        return _cancelled_outcome()

    if slot_exc is not None:
        if not task.cancel_token.try_commit():
            return _cancelled_outcome()
        saved_p = stash_fn()
        res_err = _make_pipeline_result(
            task.seq_id,
            task.audio_source,
            st,
            refined=stage2_ref_res,
            saved_audio=saved_p,
            error=redact_fn(slot_exc),
        )
        sum_err = summarize_fn(res_err)
        if not sum_err["asr_provider"]:
            sum_err["asr_provider"] = getattr(asr_provider, "provider_name", "")
        if not sum_err["refiner_provider"]:
            sum_err["refiner_provider"] = getattr(refiner, "provider_name", "")
        hud_st = "error_retry" if saved_p else "error"
        return sum_err, hud_st, 0, ("" if task.recorder_lost else "error")

    if st.skipped_reason:
        if not task.cancel_token.try_commit():
            return _cancelled_outcome()
        sr = st.skipped_reason
        saved_p = stash_fn() if sr == "empty_asr" else ""
        skip_err = (
            "macOS AVFoundation captured all-zero audio frames (>0.5s); check headset connection/mute state, "
            "or check Microphone TCC permission and run 'agent-voice-input restart' inside a local macOS terminal (outside SSH/SSH-tmux)"
            if sr == "mic_no_stream" and task.audio_source == "avfoundation"
            else ""
        )
        res_skip = _make_pipeline_result(
            task.seq_id,
            task.audio_source,
            st,
            skipped_reason=sr,
            saved_audio=saved_p,
            error=skip_err,
        )
        sum_skip = summarize_fn(res_skip)
        eff_sr, hud_st, hud_dur_ms, beep_k = classify_skipped_commit_hud(
            sr, recorder_lost=task.recorder_lost, saved_audio=saved_p
        )
        sum_skip["skipped_reason"] = eff_sr
        return sum_skip, hud_st, hud_dur_ms, beep_k

    ref_res = stage2_ref_res
    if (
        stop_evt.is_set()
        or task.cancel_token.is_cancelled()
        or (ref_res is not None and ref_res.used_fallback in ("cancelled", "shutdown"))
    ):
        return _cancelled_outcome()

    assert st.asr_res is not None
    eff_redact_text = (
        redact_text_fn if redact_text_fn is not None else (lambda s: redact_secrets(s, env))
    )
    inline_hw = ref_res.inline_hotwords if ref_res is not None else None
    if _is_pure_inline_hotword_command(ref_res):
        if not task.cancel_token.try_commit():
            return _cancelled_outcome()
        if st.asr_missed_chunks > 0:
            st.inline_hotwords_apply = None
            saved_p = stash_fn()
            hud_st = "partial_asr" if saved_p else "partial_asr_unsaved"
            res_cmd_partial = _make_pipeline_result(
                task.seq_id,
                task.audio_source,
                st,
                skipped_reason="partial_asr",
                refined=ref_res,
                saved_audio=saved_p,
            )
            return summarize_fn(res_cmd_partial), hud_st, 0, ""
        apply_res = _apply_inline_hotwords_outcome(
            inline_hw,
            env=env,
            dry_run=bool(task.no_paste or task.audio_source in ("selftest_wav", "probe_route")),
            draft=st.asr_res.text,
            redact_fn=eff_redact_text,
            lang=ui_lang,
        )
        st.inline_hotwords_apply = apply_res
        if (
            recent_utterances is not None
            and (
                clear_scope := _changed_inline_scope(
                    st, apply_res, history_gen=recent_utterances_gen
                )
            )
        ):
            recent_utterances.clear_scope(clear_scope)
        res_cmd = _make_pipeline_result(
            task.seq_id,
            task.audio_source,
            st,
            ok=True,
            refined=ref_res,
            inline_hotwords_apply=apply_res,
        )
        if on_archive_ready is not None:
            try:
                on_archive_ready(res_cmd)
            except Exception:
                pass
        return summarize_fn(res_cmd), "", 0, ""

    final_text = (ref_res.text.strip() if ref_res else "") or st.asr_res.text.strip()

    deliver_ms = 0
    paste_out: PasteOutcome | None = None
    if task.no_paste or platform is None:
        if not task.cancel_token.try_commit():
            return _cancelled_outcome()
    else:
        try:
            verifier = _make_desktop_same_window_verifier(st, tracker=tracker, env=env)
            t_deliv0 = time.monotonic()
            paste_out = deliver_fn(task, final_text, st.win, verifier)
            deliver_ms = _elapsed_ms(t_deliv0)
        except OperationCancelled as cancel_exc:
            return _cancelled_outcome(cancel_exc.reason)
        except Exception as deliv_exc:
            if stop_evt.is_set() or task.cancel_token.is_cancelled():
                return _cancelled_outcome()
            if not task.cancel_token.try_commit():
                return _cancelled_outcome()
            deliver_ms = _elapsed_ms(t_deliv0)
            saved_p = stash_fn()
            res_deliv_err = _make_pipeline_result(
                task.seq_id,
                task.audio_source,
                st,
                final_text=final_text,
                skipped_reason="delivery_error",
                refined=ref_res,
                paste=PasteOutcome(False, False, "delivery_error", st.win.process, False),
                deliver_ms=deliver_ms,
                saved_audio=saved_p,
                error=redact_fn(deliv_exc),
            )
            hud_st = "paste_failed_retry" if saved_p else "paste_failed"
            beep_k = "" if task.recorder_lost else "error"
            return summarize_fn(res_deliv_err), hud_st, hud_dur_ms, beep_k
        if paste_out.reason == "cancelled" or task.cancel_token.is_cancelled():
            return _cancelled_outcome()
        task.cancel_token.try_commit()

    apply_res = _apply_inline_hotwords_outcome(
        _inline_after_delivery(inline_hw, st.asr_missed_chunks),
        env=env,
        dry_run=bool(task.no_paste or task.audio_source in ("selftest_wav", "probe_route")),
        draft=st.asr_res.text,
        redact_fn=eff_redact_text,
        lang=ui_lang,
    )
    st.inline_hotwords_apply = apply_res
    if (
        recent_utterances is not None
        and (
            clear_scope := _changed_inline_scope(
                st, apply_res, history_gen=recent_utterances_gen
            )
        )
    ):
        recent_utterances.clear_scope(clear_scope)

    delivery_failed = paste_out is not None and not paste_out.pasted and not paste_out.clipboard
    saved_p = stash_fn() if (delivery_failed or st.asr_missed_chunks > 0) else ""
    delivery_failed, eff_skip, hud_st, beep_k = classify_delivered_commit_hud(
        paste_out,
        asr_missed_chunks=st.asr_missed_chunks,
        recorder_lost=task.recorder_lost,
        saved_audio=saved_p,
        refiner_fallback=(ref_res.used_fallback if ref_res is not None else ""),
    )
    if hud_st == "refiner_fallback":
        copied_only = bool(paste_out and not paste_out.pasted and paste_out.clipboard)
        hud_dur_ms = 4500 if copied_only else 4000
    res_ok = _make_pipeline_result(
        task.seq_id,
        task.audio_source,
        st,
        ok=(not delivery_failed),
        final_text=final_text,
        skipped_reason=eff_skip,
        refined=ref_res,
        paste=paste_out,
        deliver_ms=deliver_ms,
        saved_audio=saved_p,
        inline_hotwords_apply=apply_res,
    )
    st.used_clipboard_paste = bool(paste_out and paste_out.used_clipboard_paste)
    if (
        not delivery_failed
        and not task.no_paste
        and paste_out is not None
        and (paste_out.pasted or paste_out.clipboard)
        and final_text
        and task.audio_source not in ("selftest_wav", "probe_route")
        and on_delivery_recorded is not None
    ):
        try:
            st.recent_delivery_recoverable = bool(on_delivery_recorded(res_ok))
        except Exception:
            st.recent_delivery_recoverable = False
    _maybe_commit_general_history(
        general_history=general_history,
        st=st,
        audio_source=task.audio_source,
        no_paste=bool(task.no_paste),
        delivery_failed=delivery_failed,
        paste_out=paste_out,
        ref_res=ref_res,
        final_text=final_text,
        asr_provider=asr_provider,
        refiner=refiner,
        refiner_provider=refiner_provider,
        redact_text_fn=redact_text_fn,
        env=env,
        can_commit_fn=can_commit_history_fn,
        on_committed=on_history_committed,
    )
    if (
        recent_utterances is not None
        and inline_commands_enabled
        and not task.no_paste
        and _is_recent_candidate(res_ok)
        and (can_record_recent_fn is None or can_record_recent_fn())
    ):
        if rec_scope := _resolve_recent_utterance_scope_key(st, history_gen=recent_utterances_gen):
            recent_utterances.record(
                st.asr_res.text.strip(),
                final_text,
                mode=st.eff_mode,
                scope_key=rec_scope,
                redact_fn=eff_redact_text,
            )
    if not delivery_failed and on_archive_ready is not None:
        try:
            on_archive_ready(res_ok)
        except Exception:
            pass
    return summarize_fn(res_ok), hud_st, hud_dur_ms, beep_k


def run_selftest_wav_request(
    req: Mapping[str, Any],
    *,
    wav_path: Path,
    origin_win: ForegroundWindow,
    deliver: bool,
    eff_deadline: float | None,
    stop_evt: threading.Event,
    cancel_token: CancelToken | None,
    peer_disconnected: Callable[[], bool] | None,
    cfg: Config,
    creds: ProviderCredentials,
    selftest_tracker: Any,
    asr_provider: BaseAsrProvider,
    refiner: BaseRefiner,
    platform: Any,
    runtime_dir: Path,
    env: Mapping[str, str],
    known_cwds_snap: Sequence[str],
    alloc_seq_fn: Callable[[bool], int],
    deliver_for_selftest_fn: Callable[..., PasteOutcome],
    build_summary_fn: Callable[[int, PipelineResult, bool], dict[str, Any]],
    record_diag_fn: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Execute ``selftest_wav`` with bounded cancellation/deadline wiring."""
    req_cancel = CancelToken()
    parent_hook_id = 0
    deadline_timer: threading.Timer | None = None
    if cancel_token is not None:
        parent_hook_id = cancel_token.register_abort(
            lambda: req_cancel.cancel(cancel_token.reason or "shutdown")
        )
    if eff_deadline is not None:
        rem_sec = eff_deadline - time.monotonic()
        if rem_sec <= 0.0:
            req_cancel.cancel("client_timeout")
        else:
            deadline_timer = threading.Timer(rem_sec, lambda: req_cancel.cancel("client_timeout"))
            deadline_timer.daemon = True
            deadline_timer.start()

    def _abort_reason() -> str:
        if stop_evt.is_set():
            req_cancel.cancel("shutdown")
            return "shutdown"
        if cancel_token is not None and cancel_token.is_cancelled():
            rsn = cancel_token.reason or "shutdown"
            req_cancel.cancel(rsn)
            return rsn
        if req_cancel.is_cancelled():
            return req_cancel.reason or "cancelled"
        if eff_deadline is not None and time.monotonic() >= eff_deadline:
            req_cancel.cancel("client_timeout")
            return req_cancel.reason or "client_timeout"
        if peer_disconnected is not None and peer_disconnected():
            req_cancel.cancel("client_disconnected")
            return req_cancel.reason or "client_disconnected"
        return ""

    try:
        if init_abort := _abort_reason():
            if init_abort == "shutdown":
                return {"ok": False, "error": "daemon stopping"}
            return {
                "ok": False,
                "skipped_reason": init_abort,
                "error": init_abort,
                "pasted": False,
                "clipboard": False,
            }
        no_diag = req.get("no_diag") is True or req.get("no_telemetry") is True
        cur_seq = alloc_seq_fn(no_diag)
        deliver_hook = (
            (lambda text, **kw: deliver_for_selftest_fn(text, cancel_token=req_cancel, **kw))
            if deliver
            else None
        )
        res = run_pipeline_once(
            wav_path,
            cfg=cfg,
            creds=creds,
            tracker=selftest_tracker,
            asr_provider=asr_provider,
            refiner=refiner,
            platform=platform,
            origin_window=origin_win,
            audio_source="selftest_wav",
            seq_id=cur_seq,
            dry_run=(not deliver),
            is_cancelled=lambda: bool(_abort_reason()),
            cancel_token=req_cancel,
            deliver_text_fn=deliver_hook,
            runtime_dir=runtime_dir,
            env=env,
            mode=str(req.get("mode") or "auto"),
            known_cwds_override=known_cwds_snap,
            isolate_refiner_session=True,
            allow_fast=False,
        )
        summary = build_summary_fn(cur_seq, res, not deliver)
        if not no_diag and not stop_evt.is_set():
            record_diag_fn(summary)
        return format_selftest_wav_response(cur_seq, res, summary)
    finally:
        if deadline_timer is not None:
            deadline_timer.cancel()
        if cancel_token is not None and parent_hook_id:
            cancel_token.unregister_abort(parent_hook_id)
