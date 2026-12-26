"""Stateless programmatic audio transcription (Python API & ``transcribe --json`` CLI).

Zero desktop side effects: never instantiates ``VoiceInputDaemon``, ``GeneralHistoryStore``,
or platform bridge classes, never writes desktop state, archive, general history, failed queue,
or diagnostic log files, and never reads ``hotwords/personal.txt`` from disk. Only ``mp4_aac``
seekable temp-file fallback (when pipe decoding fails or returns empty PCM, e.g. non-faststart
MP4), isolated per-request ``0700`` workdirs for local CLI refiners, or OAuth token refresh may
touch controlled private temp/auth files.
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from typing import Any, BinaryIO, Callable, Mapping, Sequence

from . import _os_compat
from .asr_base import AsrError
from .asr_providers import create_asr_provider
from .audio_proc import (
    AudioError,
    DECODE_DEFAULT_TIMEOUT_SEC,
    DECODE_MAX_DURATION_SEC,
    DECODE_MAX_INPUT_BYTES,
    SUPPORTED_AUDIO_FORMATS,
    decode_audio_bytes_to_wav,
    process_wav,
)
from .cancel import CancelToken, OperationCancelled, deadline_after, remaining
from .config import (
    AudioConfig,
    Config,
    ConfigError,
    load_config,
    redact_secrets,
    resolve_credentials,
)
from .hotwords import dedupe_hotwords_ci, validate_hotword_term
from .hotwords_budget import (
    format_stage2_vocabulary_hints_with_overflow,
    recall_stage2_overflow_vocabulary_hints,
)
from .http_transport import HttpTransport
from .llm_common import AsrContext, strip_lenticular_artifacts
from .refiner import create_refiner, resolve_pipeline_snapshot
from .refiner_core import NoopRefiner

SCHEMA_VERSION = 1
MAX_STDIN_BYTES = 6 * 1024 * 1024
MAX_AUDIO_BYTES = DECODE_MAX_INPUT_BYTES
MAX_DURATION_SEC = DECODE_MAX_DURATION_SEC
MAX_CONTEXT_CHARS = 500
MAX_HOTWORDS = 1000
MAX_REQUEST_ID_CHARS = 64
MIN_TIMEOUT_MS = 1000
MAX_TIMEOUT_MS = 60000
DEFAULT_TIMEOUT_MS_ASR_ONLY = 15000
DEFAULT_TIMEOUT_MS_WITH_REFINE = 30000

EXIT_OK, EXIT_ERROR, EXIT_INVALID, EXIT_SKIPPED = 0, 1, 2, 3

_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_META_MAX_LEN = 80
_LOCAL_CLI_REFINERS: frozenset[str] = frozenset({"agy", "codex-cli"})
_INVALID_ERROR_CODES: frozenset[str] = frozenset({
    "unsupported_version", "invalid_request", "payload_too_large",
    "unsupported_audio_format", "audio_decode_failed", "audio_too_long",
})
_ERROR_MESSAGES: dict[str, str] = {
    "unsupported_version": "Unsupported schema_version; expected 1.",
    "invalid_request": "Invalid request payload.",
    "payload_too_large": "Request or audio payload exceeds size limit.",
    "unsupported_audio_format": "Unsupported audio_format.",
    "audio_decode_failed": "Failed to decode audio payload.",
    "audio_too_long": "Audio duration exceeds 60 second limit.",
    "ffmpeg_unavailable": "Required ffmpeg binary is unavailable.",
    "config_error": "Invalid or incomplete transcription configuration.",
    "unsupported_asr_mode": "Single-hop ASR mode is not supported by transcribe.",
    "asr_failed": "Speech recognition request failed.",
    "empty_asr": "Speech recognition returned empty text.",
    "timeout": "Transcription request timed out.",
    "cancelled": "Transcription request was cancelled.",
    "internal_error": "Internal transcription error.",
}


def _elapsed_ms(t0: float, clock_fn: Callable[[], float] = time.monotonic) -> int:
    return max(0, int(round((clock_fn() - t0) * 1000)))


def _is_valid_utf8_str(value: str) -> bool:
    """Return False for strings containing lone UTF-16 surrogate code points."""
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _sanitize_metadata(
    raw: Any,
    *,
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
    max_len: int = _META_MAX_LEN,
) -> str:
    txt = str(raw or "")
    if not txt:
        return ""
    if not _is_valid_utf8_str(txt):
        txt = txt.encode("utf-8", errors="replace").decode("utf-8")
    txt = redact_secrets(txt, env=env, cfg=cfg)
    txt = _CTRL_CHAR_RE.sub(" ", txt)
    txt = " ".join(txt.split())
    if max_len > 3 and len(txt) > max_len:
        return txt[: max_len - 3].rstrip() + "..."
    return txt[:max_len]


def _sanitize_request_id_metadata(
    raw: str | None,
    *,
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
) -> str | None:
    if raw is None:
        return None
    if not raw:
        return ""
    if not _is_valid_utf8_str(raw):
        return None
    if redact_secrets(raw, env=env, cfg=cfg) != raw:
        return None
    return raw


def _build_response(
    *,
    request_id: str | None = "",
    ok: bool = False,
    text: str = "",
    raw_text: str = "",
    refined: bool = False,
    provider: str = "",
    model: str = "",
    refiner_provider: str = "",
    refiner_model: str = "",
    refine_fallback: bool = False,
    refine_error: str | None = None,
    skipped_reason: str | None = None,
    audio_duration_ms: int | None = None,
    latency_ms: int = 0,
    timings_ms: Mapping[str, int] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    t = timings_ms or {}
    eff_error_message = (
        _sanitize_metadata(error_message, env=env, cfg=cfg, max_len=240)
        if error_message
        else (_ERROR_MESSAGES.get(error_code, "") if error_code else "")
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "request_id": _sanitize_request_id_metadata(request_id, env=env, cfg=cfg),
        "ok": ok,
        "text": text,
        "raw_text": raw_text,
        "refined": refined,
        "provider": _sanitize_metadata(provider, env=env, cfg=cfg),
        "model": _sanitize_metadata(model, env=env, cfg=cfg),
        "refiner_provider": _sanitize_metadata(refiner_provider, env=env, cfg=cfg),
        "refiner_model": _sanitize_metadata(refiner_model, env=env, cfg=cfg),
        "refine_fallback": refine_fallback,
        "refine_error": refine_error,
        "skipped_reason": skipped_reason,
        "audio_duration_ms": audio_duration_ms,
        "latency_ms": max(0, int(latency_ms)),
        "timings_ms": {k: max(0, int(t.get(k, 0))) for k in ("decode", "gate", "asr", "refine")},
        "error_code": error_code,
        "error_message": eff_error_message,
    }


def exit_code_for_response(resp: Mapping[str, Any]) -> int:
    """Map a response dict to the 4-level CLI exit code (0=ok, 2=invalid, 3=skipped, 1=error)."""
    if resp.get("ok"):
        return EXIT_OK
    if resp.get("skipped_reason"):
        return EXIT_SKIPPED
    return EXIT_INVALID if resp.get("error_code") in _INVALID_ERROR_CODES else EXIT_ERROR


def _sanitize_request_id(raw: Any) -> tuple[str, str | None]:
    if raw is None:
        return "", None
    if not isinstance(raw, str) or not _is_valid_utf8_str(raw):
        return "", "invalid_request"
    cleaned = _CTRL_CHAR_RE.sub("", raw).strip()
    return ("", "invalid_request") if len(cleaned) > MAX_REQUEST_ID_CHARS else (cleaned, None)


def _validate_hotwords_arg(raw: Any) -> tuple[tuple[str, ...], str | None]:
    if raw is None:
        return (), None
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence) or len(raw) > MAX_HOTWORDS:
        return (), "invalid_request"
    valid: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not _is_valid_utf8_str(item):
            return (), "invalid_request"
        try:
            valid.append(validate_hotword_term(item))
        except ValueError:
            return (), "invalid_request"
    return tuple(dedupe_hotwords_ci(valid)), None


def _validate_asr_override(raw: Any) -> tuple[tuple[str, str] | None, str | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, Mapping) or set(raw.keys()) != {"provider", "model"}:
        return None, "invalid_request"
    prov, mod = raw.get("provider"), raw.get("model")
    if (
        not isinstance(prov, str)
        or not isinstance(mod, str)
        or not _is_valid_utf8_str(prov)
        or not _is_valid_utf8_str(mod)
        or not prov.strip()
        or not mod.strip()
    ):
        return None, "invalid_request"
    return (prov.strip(), mod.strip()), None


def _decode_base64_audio(raw: Any) -> tuple[bytes, str | None]:
    if not isinstance(raw, str):
        return b"", "invalid_request"
    s = raw.strip()
    if not s or s.lower().startswith("data:"):
        return b"", "invalid_request"
    if len(s) > ((MAX_AUDIO_BYTES + 2) // 3) * 4 + 4:
        return b"", "payload_too_large"
    try:
        audio_bytes = base64.b64decode(s.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return b"", "invalid_request"
    if not audio_bytes:
        return b"", "audio_decode_failed"
    return (b"", "payload_too_large") if len(audio_bytes) > MAX_AUDIO_BYTES else (audio_bytes, None)


def _load_isolated_config(
    *,
    config_path: str | None,
    asr_override: tuple[str, str] | None,
    env: Mapping[str, str] | None,
    refine: bool = True,
) -> tuple[Config, dict[str, str]]:
    cli_ov: dict[str, Any] = {}
    if asr_override:
        cli_ov["asr.provider"] = asr_override[0]
        cli_ov["asr.model"] = asr_override[1]
    if not refine:
        # Force refiner off before _validate_refiner_config() so refine=False never probes OAuth/codex.
        cli_ov["refiner.provider"] = "off"
        cli_ov["refiner.fast"] = False
    cfg, merged_env = load_config(
        config_path=config_path, cli_overrides=cli_ov or None, env=env, is_macbook=False
    )
    # Mutate in place to preserve RefinerConfig internal flags (e.g. _model_explicit).
    cfg.archive.save_audio = False
    cfg.archive.save_transcripts = False
    cfg.hotwords.inline_commands = False
    cfg.refiner.general_history.enabled = False
    cfg.refiner.general_history.persist = "off"
    cfg.refiner.include_git_status = False
    cfg.refiner.cold_start_fallback = "off"
    cfg.refiner.extra_instructions = ()
    cfg.refiner.fast = False
    cfg.refiner.force_on_single_hop = False
    return cfg, merged_env


def _build_recalled_vocabulary(recalled_hotwords: str, context: str) -> str:
    parts = [recalled_hotwords.strip()] if recalled_hotwords.strip() else []
    clean_ctx = " ".join(context.split())
    if clean_ctx:
        parts.append(
            "Topic/scene reference (read-only spelling reference only; never add unspoken text): "
            + clean_ctx
        )
    return "\n".join(parts)


def _is_asr_timeout_error(err: AsrError, deadline: float, clock_fn: Callable[[], float]) -> bool:
    rem = remaining(deadline, clock=clock_fn)
    if rem is not None and rem <= 0.0:
        return True
    reason = str(getattr(err, "retry_reason", "") or "").strip().lower()
    if reason in ("timeout", "budget_timeout", "connect_timeout", "read_timeout"):
        return True
    low = str(err).lower()
    return "timed out" in low or "timeout" in low


def _is_asr_config_error(err: AsrError) -> bool:
    low = str(err).lower()
    return (
        ("missing " in low and ("api key" in low or "app id" in low))
        or ("api_key_env" in low and "not set" in low)
    )


def _create_isolated_refiner_runtime_dir() -> Path:
    tmp_dir = tempfile.mkdtemp(prefix="avi-tr-rt-")
    try:
        _os_compat.chmod_private(tmp_dir, 0o700, is_dir=True)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return Path(tmp_dir)


def _cleanup_isolated_refiner_runtime_dir(
    rt_dir: Path, *, sleep_fn: Callable[[float], None] = time.sleep
) -> None:
    for attempt in range(3):
        try:
            shutil.rmtree(rt_dir)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt < 2:
                sleep_fn(0.02 * (attempt + 1))
        except OSError:
            break
    shutil.rmtree(rt_dir, ignore_errors=True)


def _run_stateless_refinement(
    *,
    cfg: Config,
    creds: Any,
    merged_env: Mapping[str, str],
    asr_res: Any,
    raw_text: str,
    terms: tuple[str, ...],
    clean_ctx: str,
    abs_deadline: float,
    ext_tok: CancelToken,
    transport: HttpTransport | None,
    clock_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, Any], int]:
    """Run Stage 2 stateless refinement and return ``(response_kwargs, refine_ms)``.

    Guarantees ``refiner.close()`` and isolated ``0700`` workdir teardown finish before
    post-cleanup cancellation vs fallback arbitration (R1-3 invariant); callers also pass
    the returned kwargs through ``_resp`` so outer cancellation always wins over fallback.
    """
    def _fallback(reason: str, *, r_prov: str = "", r_mod: str = "") -> dict[str, Any]:
        return dict(
            ok=True, text=raw_text, raw_text=raw_text, refined=False,
            provider=asr_res.provider, model=asr_res.model,
            refiner_provider=r_prov, refiner_model=r_mod,
            refine_fallback=True, refine_error=reason,
        )

    def _cancelled(*, r_prov: str = "", r_mod: str = "") -> dict[str, Any]:
        return dict(
            provider=asr_res.provider, model=asr_res.model,
            refiner_provider=r_prov, refiner_model=r_mod, error_code="cancelled",
        )

    configured_ref_budget = max(0.05, float(cfg.refiner.timeout_sec))
    t_ref = clock_fn()
    ref_deadline = min(abs_deadline, t_ref + configured_ref_budget)
    rem_probe = remaining(ref_deadline, clock=clock_fn)
    if rem_probe is not None and rem_probe <= 0.05:
        return _fallback("refiner_timeout"), 0

    try:
        pipe_snap = resolve_pipeline_snapshot(
            cfg, creds, merged_env,
            codex_timeout_sec=3.0,
            codex_deadline=ref_deadline,
            clock_fn=clock_fn,
        )
    except Exception:
        return _fallback("refiner_config_error"), _elapsed_ms(t_ref, clock_fn)

    if ext_tok.is_cancelled():
        return _cancelled(), _elapsed_ms(t_ref, clock_fn)

    resolved_prov = pipe_snap.provider
    if resolved_prov == "off":
        return _fallback("refiner_disabled", r_prov="off"), _elapsed_ms(t_ref, clock_fn)
    if resolved_prov == "codex-cli" and isinstance(pipe_snap.codex_cli_status, Mapping):
        codex_state = str(pipe_snap.codex_cli_status.get("state") or "").strip().lower()
        if codex_state == "error":
            refine_ms = _elapsed_ms(t_ref, clock_fn)
            reason_low = str(pipe_snap.codex_cli_status.get("reason") or "").lower()
            rem_now = remaining(ref_deadline, clock=clock_fn)
            err_tag = (
                "refiner_timeout"
                if ("timed out" in reason_low or "timeout" in reason_low or (rem_now is not None and rem_now <= 0.05))
                else "refiner_failed"
            )
            return _fallback(err_tag, r_prov="codex-cli"), refine_ms

    vocab_hints, overflow_entries = format_stage2_vocabulary_hints_with_overflow(terms)
    recalled_vocab = _build_recalled_vocabulary(
        recall_stage2_overflow_vocabulary_hints(raw_text, overflow_entries), clean_ctx
    )

    rem_before_create = remaining(ref_deadline, clock=clock_fn)
    if rem_before_create is not None and rem_before_create <= 0.05:
        return _fallback("refiner_timeout", r_prov=resolved_prov), _elapsed_ms(t_ref, clock_fn)
    if rem_before_create is not None:
        cfg.refiner.timeout_sec = min(configured_ref_budget, rem_before_create)

    local_rt_dir: Path | None = None
    refiner = None
    timed_out_evt = threading.Event()
    ref_res = None
    early_fallback_reason: str | None = None
    early_r_prov = resolved_prov
    early_cancelled = False

    def _run_managed() -> None:
        nonlocal local_rt_dir, refiner, ref_res, early_fallback_reason, early_r_prov, early_cancelled
        if resolved_prov in _LOCAL_CLI_REFINERS:
            local_rt_dir = _create_isolated_refiner_runtime_dir()
        try:
            refiner = create_refiner(
                cfg, creds, env=merged_env, runtime_dir=local_rt_dir, transport=transport,
                clock_fn=clock_fn, sleep_fn=sleep_fn, resolved_provider=resolved_prov,
            )
        except Exception:
            early_fallback_reason = "refiner_config_error"
            return
        if ext_tok.is_cancelled():
            early_cancelled = True
            return
        if isinstance(refiner, NoopRefiner) or refiner.provider_name == "off":
            early_fallback_reason = "refiner_disabled"
            early_r_prov = "off"
            return
        early_r_prov = str(getattr(refiner, "provider_name", "") or resolved_prov)
        rem_for_refine = remaining(ref_deadline, clock=clock_fn)
        if rem_for_refine is not None and rem_for_refine <= 0.05:
            early_fallback_reason = "refiner_timeout"
            return
        if rem_for_refine is not None:
            cfg.refiner.timeout_sec = min(configured_ref_budget, rem_for_refine)
        timer: threading.Timer | None = None
        with ext_tok.child() as ref_tok:
            if clock_fn is time.monotonic and rem_for_refine is not None:
                def _on_refine_deadline() -> None:
                    timed_out_evt.set()
                    ref_tok.cancel("timeout")

                timer = threading.Timer(max(0.01, rem_for_refine), _on_refine_deadline)
                timer.daemon = True
                timer.start()
            try:
                ref_res = refiner.refine(
                    asr_res, mode="general", session_key="", tracker=None, workspace_cwd="",
                    vocabulary_hints=vocab_hints, recalled_vocabulary=recalled_vocab,
                    general_history=(), recent_utterances=(), cancel_token=ref_tok, allow_fast=False,
                )
            except BaseException as exc:
                if not isinstance(exc, (OperationCancelled, Exception)):
                    raise
                if ext_tok.is_cancelled():
                    early_cancelled = True
                else:
                    early_fallback_reason = (
                        "refiner_timeout" if timed_out_evt.is_set() else "refiner_failed"
                    )
            finally:
                if timer is not None:
                    timer.cancel()

    try:
        _run_managed()
    except Exception:
        early_fallback_reason = "refiner_config_error"
    finally:
        if refiner is not None:
            try:
                refiner.close()
            except Exception:  # pragma: no cover - best-effort refiner close
                pass
        if local_rt_dir is not None:
            _cleanup_isolated_refiner_runtime_dir(local_rt_dir, sleep_fn=sleep_fn)

    refine_ms = _elapsed_ms(t_ref, clock_fn)
    if early_cancelled or ext_tok.is_cancelled():
        return _cancelled(
            r_prov=ref_res.provider if ref_res is not None else "",
            r_mod=ref_res.model if ref_res is not None else "",
        ), refine_ms
    if early_fallback_reason is not None:
        return _fallback(early_fallback_reason, r_prov=early_r_prov), refine_ms
    assert ref_res is not None
    rem_post_ref = remaining(ref_deadline, clock=clock_fn)
    if timed_out_evt.is_set() or ref_res.used_fallback == "timeout" or (rem_post_ref is not None and rem_post_ref <= 0.0):
        return _fallback("refiner_timeout", r_prov=ref_res.provider, r_mod=ref_res.model), refine_ms
    if ref_res.used_fallback:
        warn_low = (ref_res.warning or "").lower()
        reason = "refiner_timeout" if ("timed out" in warn_low or "timeout" in warn_low) else "refiner_failed"
        return _fallback(reason, r_prov=ref_res.provider, r_mod=ref_res.model), refine_ms
    refined_text = ref_res.text.strip()
    if ref_res.draft_backfilled or not refined_text:
        return _fallback("refiner_empty", r_prov=ref_res.provider, r_mod=ref_res.model), refine_ms
    if not _is_valid_utf8_str(refined_text):
        return _fallback("refiner_failed", r_prov=ref_res.provider, r_mod=ref_res.model), refine_ms
    return dict(
        ok=True, text=refined_text, raw_text=raw_text, refined=True,
        provider=asr_res.provider, model=asr_res.model,
        refiner_provider=ref_res.provider, refiner_model=ref_res.model,
    ), refine_ms


def transcribe_audio(
    audio_bytes: bytes | bytearray | memoryview,
    audio_format: str,
    *,
    refine: bool = False,
    context: str | None = None,
    hotwords: Sequence[str] | None = None,
    asr: Mapping[str, Any] | None = None,
    timeout_ms: int | None = None,
    request_id: str | None = None,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
    cancel_token: CancelToken | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Statelessly decode, gate, transcribe, and optionally refine a single audio payload."""
    t_total = clock_fn()
    timings = {"decode": 0, "gate": 0, "asr": 0, "refine": 0}
    audio_duration_ms: int | None = None
    req_id = ""
    cfg_for_redact: Config | None = None
    env_for_redact: Mapping[str, str] | None = env
    ext_tok = cancel_token if cancel_token is not None else CancelToken()
    enforce_cancel = False

    def _resp(**kw: Any) -> dict[str, Any]:
        if enforce_cancel and ext_tok.is_cancelled():
            return _build_response(
                request_id=req_id,
                provider=str(kw.get("provider") or ""),
                model=str(kw.get("model") or ""),
                refiner_provider=str(kw.get("refiner_provider") or ""),
                refiner_model=str(kw.get("refiner_model") or ""),
                audio_duration_ms=audio_duration_ms,
                latency_ms=_elapsed_ms(t_total, clock_fn),
                timings_ms=timings,
                error_code="cancelled",
                env=env_for_redact,
                cfg=cfg_for_redact,
            )
        kw.setdefault("request_id", req_id)
        kw.setdefault("audio_duration_ms", audio_duration_ms)
        kw.setdefault("latency_ms", _elapsed_ms(t_total, clock_fn))
        kw.setdefault("timings_ms", timings)
        kw.setdefault("env", env_for_redact)
        kw.setdefault("cfg", cfg_for_redact)
        return _build_response(**kw)

    req_id, err = _sanitize_request_id(request_id)
    if err:
        return _resp(error_code=err)
    if not isinstance(refine, bool) or not isinstance(audio_format, str) or not audio_format.strip():
        return _resp(error_code="invalid_request")
    fmt = audio_format.strip().lower()
    if fmt not in SUPPORTED_AUDIO_FORMATS:
        return _resp(error_code="unsupported_audio_format")
    if not isinstance(audio_bytes, (bytes, bytearray, memoryview)):
        return _resp(error_code="invalid_request")
    raw_audio = bytes(audio_bytes)
    if not raw_audio:
        return _resp(error_code="audio_decode_failed")
    if len(raw_audio) > MAX_AUDIO_BYTES:
        return _resp(error_code="payload_too_large")

    if context is None:
        clean_ctx = ""
    elif not isinstance(context, str) or not _is_valid_utf8_str(context) or len(context.strip()) > MAX_CONTEXT_CHARS:
        return _resp(error_code="invalid_request")
    else:
        clean_ctx = context.strip()

    terms, err = _validate_hotwords_arg(hotwords)
    if err:
        return _resp(error_code=err)
    asr_override, err = _validate_asr_override(asr)
    if err:
        return _resp(error_code=err)
    if timeout_ms is None:
        eff_timeout_ms = DEFAULT_TIMEOUT_MS_WITH_REFINE if refine else DEFAULT_TIMEOUT_MS_ASR_ONLY
    elif isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or not (MIN_TIMEOUT_MS <= timeout_ms <= MAX_TIMEOUT_MS):
        return _resp(error_code="invalid_request")
    else:
        eff_timeout_ms = timeout_ms

    enforce_cancel = True
    if ext_tok.is_cancelled():
        return _resp(error_code="cancelled")
    abs_deadline = deadline_after(eff_timeout_ms / 1000.0, clock=clock_fn)

    try:
        cfg, merged_env = _load_isolated_config(
            config_path=config_path, asr_override=asr_override, env=env, refine=refine
        )
        cfg_for_redact = cfg
        env_for_redact = merged_env
        creds = resolve_credentials(cfg, merged_env)
        asr_provider = create_asr_provider(
            cfg, creds, env=merged_env, transport=transport, clock_fn=clock_fn, sleep_fn=sleep_fn
        )
    except (ConfigError, AsrError):
        return _resp(error_code="config_error")

    try:
        asr_prov_name = str(getattr(asr_provider, "provider_name", "") or "")
        if bool(getattr(asr_provider, "single_hop", False)):
            return _resp(provider=asr_prov_name, error_code="unsupported_asr_mode")

        # 1. Decode to bounded canonical 16 kHz mono WAV
        t_dec = clock_fn()
        try:
            wav_bytes = decode_audio_bytes_to_wav(
                raw_audio, fmt, max_input_bytes=MAX_AUDIO_BYTES, max_duration_sec=MAX_DURATION_SEC,
                timeout_sec=DECODE_DEFAULT_TIMEOUT_SEC,
                deadline=abs_deadline,
                env=merged_env, cancel_token=ext_tok, clock_fn=clock_fn, sleep_fn=sleep_fn,
            )
        except OperationCancelled:
            timings["decode"] = _elapsed_ms(t_dec, clock_fn)
            return _resp(error_code="cancelled")
        except AudioError as exc:
            timings["decode"] = _elapsed_ms(t_dec, clock_fn)
            return _resp(error_code=exc.code if exc.code in _ERROR_MESSAGES else "audio_decode_failed")
        timings["decode"] = _elapsed_ms(t_dec, clock_fn)
        if ext_tok.is_cancelled():
            return _resp(error_code="cancelled")

        # 2. Audio gate (default AudioConfig + reject_steady_noise=True)
        t_gate = clock_fn()
        try:
            gate = process_wav(wav_bytes, AudioConfig(), reject_steady_noise=True)
        except AudioError:
            timings["gate"] = _elapsed_ms(t_gate, clock_fn)
            return _resp(error_code="audio_decode_failed")
        timings["gate"] = _elapsed_ms(t_gate, clock_fn)
        audio_duration_ms = max(0, int(round(gate.duration_sec * 1000)))
        if not gate.passed:
            skipped = "steady_noise" if gate.steady_noise_gated else (gate.reason or "silence")
            return _resp(ok=False, skipped_reason=skipped)

        # 3. Stage 1 ASR (strictly isolated hotwords, zero personal.txt read, no context leakage)
        rem_asr = remaining(abs_deadline, clock=clock_fn)
        if ext_tok.is_cancelled():
            return _resp(error_code="cancelled")
        if rem_asr is not None and rem_asr <= 0.02:
            return _resp(error_code="timeout")
        if rem_asr is not None:
            cfg.asr.timeout_sec = min(float(cfg.asr.timeout_sec), rem_asr)

        asr_ctx = AsrContext(
            mode="general", hotwords=list(terms), manual_hotwords_loaded=True,
            hotwords_bucketed=True, personal_hotwords=terms, dynamic_hotwords=(),
            builtin_hotwords=(), git_status="", dialog_text="", context_blocks=(),
            git_block="", tail_vocabulary="",
        )
        t_asr = clock_fn()
        try:
            asr_kw: dict[str, Any] = {"context": asr_ctx, "cancel_token": ext_tok}
            if getattr(asr_provider, "supports_deadline", False):
                asr_kw["deadline"] = abs_deadline
            asr_res = asr_provider.transcribe(gate.wav_bytes, **asr_kw)
        except OperationCancelled:
            timings["asr"] = _elapsed_ms(t_asr, clock_fn)
            return _resp(provider=asr_prov_name, error_code="cancelled")
        except ConfigError:
            timings["asr"] = _elapsed_ms(t_asr, clock_fn)
            return _resp(provider=asr_prov_name, error_code="config_error")
        except AsrError as exc:
            timings["asr"] = _elapsed_ms(t_asr, clock_fn)
            if ext_tok.is_cancelled():
                code = "cancelled"
            elif _is_asr_config_error(exc):
                code = "config_error"
            elif _is_asr_timeout_error(exc, abs_deadline, clock_fn):
                code = "timeout"
            else:
                code = "asr_failed"
            return _resp(provider=asr_prov_name, error_code=code)
        timings["asr"] = _elapsed_ms(t_asr, clock_fn)
        if ext_tok.is_cancelled():
            return _resp(provider=asr_res.provider, model=asr_res.model, error_code="cancelled")
        rem_post_asr = remaining(abs_deadline, clock=clock_fn)
        if rem_post_asr is not None and rem_post_asr <= 0.0:
            return _resp(provider=asr_res.provider, model=asr_res.model, error_code="timeout")

        raw_text = strip_lenticular_artifacts(asr_res.text).strip()
        if not raw_text:
            return _resp(provider=asr_res.provider, model=asr_res.model, error_code="empty_asr")
        if not refine:
            return _resp(ok=True, text=raw_text, raw_text=raw_text, provider=asr_res.provider, model=asr_res.model)

        # 4. Optional Stage 2 refinement (subscription-first routing, allow_fast=False, cancel beats fallback)
        ref_kw, timings["refine"] = _run_stateless_refinement(
            cfg=cfg, creds=creds, merged_env=merged_env, asr_res=asr_res, raw_text=raw_text,
            terms=terms, clean_ctx=clean_ctx, abs_deadline=abs_deadline, ext_tok=ext_tok,
            transport=transport, clock_fn=clock_fn, sleep_fn=sleep_fn,
        )
        return _resp(**ref_kw)
    finally:
        close_asr = getattr(asr_provider, "close", None)
        if callable(close_asr):
            try:
                close_asr()
            except Exception:  # pragma: no cover - best-effort asr provider close
                pass


def _handle_request_payload(
    raw_bytes: bytes,
    *,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
    cancel_token: CancelToken | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    t0 = clock_fn()
    if len(raw_bytes) > MAX_STDIN_BYTES:
        return _build_response(latency_ms=_elapsed_ms(t0, clock_fn), error_code="payload_too_large", env=env)
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return _build_response(latency_ms=_elapsed_ms(t0, clock_fn), error_code="invalid_request", env=env)
    if not isinstance(parsed, dict):
        return _build_response(latency_ms=_elapsed_ms(t0, clock_fn), error_code="invalid_request", env=env)

    req_id, err = _sanitize_request_id(parsed.get("request_id"))
    if err:
        return _build_response(latency_ms=_elapsed_ms(t0, clock_fn), error_code=err, env=env)
    sv = parsed.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, int):
        return _build_response(request_id=req_id, latency_ms=_elapsed_ms(t0, clock_fn), error_code="invalid_request", env=env)
    if sv != SCHEMA_VERSION:
        return _build_response(request_id=req_id, latency_ms=_elapsed_ms(t0, clock_fn), error_code="unsupported_version", env=env)
    raw_refine = parsed.get("refine", False) if "refine" in parsed else False
    if not isinstance(raw_refine, bool):
        return _build_response(request_id=req_id, latency_ms=_elapsed_ms(t0, clock_fn), error_code="invalid_request", env=env)

    audio_format = parsed.get("audio_format")
    if not isinstance(audio_format, str) or not audio_format.strip():
        return _build_response(request_id=req_id, latency_ms=_elapsed_ms(t0, clock_fn), error_code="invalid_request", env=env)
    if audio_format.strip().lower() not in SUPPORTED_AUDIO_FORMATS:
        return _build_response(request_id=req_id, latency_ms=_elapsed_ms(t0, clock_fn), error_code="unsupported_audio_format", env=env)

    audio_bytes, err = _decode_base64_audio(parsed.get("audio_base64"))
    if err:
        return _build_response(request_id=req_id, latency_ms=_elapsed_ms(t0, clock_fn), error_code=err, env=env)

    return transcribe_audio(
        audio_bytes, audio_format, refine=raw_refine,
        context=parsed.get("context"), hotwords=parsed.get("hotwords"),
        asr=parsed.get("asr"), timeout_ms=parsed.get("timeout_ms"),
        request_id=req_id, config_path=config_path, env=env,
        transport=transport, cancel_token=cancel_token, clock_fn=clock_fn, sleep_fn=sleep_fn,
    )


def _read_stdin_interruptible(
    inp: BinaryIO,
    max_bytes: int,
    sig_r_fd: int,
    is_sig_hit: Callable[[], bool],
) -> bytes:
    """Read bounded stdin bytes; on POSIX pipes/sockets, wake immediately when ``sig_r_fd`` signals."""
    if is_sig_hit():
        raise OperationCancelled("cancelled")
    limit = max_bytes + 1
    if os.name != "posix" or sig_r_fd < 0:
        return inp.read(limit)
    try:
        fd = inp.fileno()
        st = os.fstat(fd)
    except (AttributeError, OSError, io.UnsupportedOperation, ValueError):
        return inp.read(limit)
    if stat.S_ISREG(st.st_mode):
        return inp.read(limit)

    selector_cls = getattr(selectors, "PollSelector", selectors.SelectSelector)
    sel = selector_cls()
    chunks: list[bytes] = []
    total = 0
    try:
        sel.register(fd, selectors.EVENT_READ, "in")
        sel.register(sig_r_fd, selectors.EVENT_READ, "sig")
        while total < limit:
            if is_sig_hit():
                raise OperationCancelled("cancelled")
            events = sel.select(timeout=0.1)
            if is_sig_hit():
                raise OperationCancelled("cancelled")
            for key, _ in events:
                if key.data == "sig":
                    raise OperationCancelled("cancelled")
                if key.data == "in":
                    chunk = os.read(fd, min(65536, limit - total))
                    if not chunk:
                        return b"".join(chunks)
                    chunks.append(chunk)
                    total += len(chunk)
        return b"".join(chunks)
    finally:
        sel.close()


def cmd_transcribe(
    *,
    as_json: bool = False,
    config_path: str | None = None,
    unsupported_flags: Sequence[str] = (),
    stdin_stream: BinaryIO | None = None,
    stdout_stream: BinaryIO | None = None,
    stderr_stream: Any = None,
    env: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
) -> int:
    """CLI entrypoint for ``agent-voice-input transcribe --json``."""
    out = sys.stdout.buffer if stdout_stream is None else stdout_stream
    err_out = sys.stderr if stderr_stream is None else stderr_stream
    bad_flags = tuple(
        f
        for raw in unsupported_flags
        if (f := _sanitize_metadata(raw, env=env, max_len=64))
    )
    if not as_json:
        if bad_flags:
            err_out.write(
                "error: transcribe requires --json and only accepts --config; "
                f"unsupported global override flag(s): {', '.join(bad_flags)}\n"
            )
        else:
            err_out.write("error: transcribe requires --json\n")
        err_out.flush()
        return EXIT_INVALID
    if bad_flags:
        resp = _build_response(
            error_code="invalid_request",
            error_message=(
                "transcribe only accepts --config; unsupported global override flag(s): "
                + ", ".join(bad_flags)
            ),
            env=env,
        )
        encoded = json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        out.write(encoded)
        out.flush()
        return EXIT_INVALID

    inp = sys.stdin.buffer if stdin_stream is None else stdin_stream
    tok = CancelToken()
    sig_hit = False
    sig_r_fd = -1
    sig_w_fd = -1
    stop_watch = threading.Event()
    watch_th: threading.Thread | None = None
    prev_handlers: list[tuple[int, Any]] = []

    if threading.current_thread() is threading.main_thread():
        if os.name == "posix":
            try:
                sig_r_fd, sig_w_fd = os.pipe()
                os.set_blocking(sig_r_fd, False)
                os.set_blocking(sig_w_fd, False)
            except OSError:  # pragma: no cover - rare fd exhaustion
                sig_r_fd = sig_w_fd = -1

        def _on_signal(_signum: int, _frame: Any) -> None:
            nonlocal sig_hit
            sig_hit = True
            if sig_w_fd >= 0:
                try:
                    os.write(sig_w_fd, b"\x01")
                except OSError:
                    pass

        for sig_name in ("SIGINT", "SIGTERM"):
            sig_num = getattr(signal, sig_name, None)
            if sig_num is None:  # pragma: no cover - platform signal availability
                continue
            try:
                prev_handlers.append((sig_num, signal.getsignal(sig_num)))
                signal.signal(sig_num, _on_signal)
            except (OSError, ValueError):  # pragma: no cover - restricted signal context
                pass
        if prev_handlers:
            def _watch_signal() -> None:
                while not stop_watch.wait(0.02):
                    if sig_hit:
                        tok.cancel("cancelled")
                        return

            watch_th = threading.Thread(target=_watch_signal, name="avi-tr-sig", daemon=True)
            watch_th.start()

    try:
        raw_bytes = _read_stdin_interruptible(inp, MAX_STDIN_BYTES, sig_r_fd, lambda: sig_hit)
        if sig_hit:
            tok.cancel("cancelled")
            resp = _build_response(error_code="cancelled")
        else:
            resp = _handle_request_payload(
                raw_bytes, config_path=config_path, env=env, transport=transport, cancel_token=tok
            )
    except (KeyboardInterrupt, OperationCancelled):
        tok.cancel("cancelled")
        resp = _build_response(error_code="cancelled")
    except Exception:
        resp = _build_response(error_code="internal_error")
    finally:
        # Restore signal handlers first so _on_signal can never touch closed self-pipe fds.
        for sig_num, prev in prev_handlers:
            try:
                signal.signal(sig_num, prev)
            except (OSError, ValueError):  # pragma: no cover - restore signal best effort
                pass
        stop_watch.set()
        if watch_th is not None:
            watch_th.join(timeout=1.0)
        for fd in (sig_r_fd, sig_w_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:  # pragma: no cover - best-effort pipe close
                    pass

    if sig_hit or tok.is_cancelled():
        raw_rid = resp.get("request_id")
        resp = _build_response(
            request_id=raw_rid if isinstance(raw_rid, str) else None,
            provider=str(resp.get("provider") or ""),
            model=str(resp.get("model") or ""),
            refiner_provider=str(resp.get("refiner_provider") or ""),
            refiner_model=str(resp.get("refiner_model") or ""),
            audio_duration_ms=resp.get("audio_duration_ms"),
            latency_ms=int(resp.get("latency_ms") or 0),
            timings_ms=resp.get("timings_ms"),
            error_code="cancelled",
            env=env,
        )

    try:
        encoded = json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    except (TypeError, ValueError, UnicodeEncodeError):
        resp = _build_response(error_code="internal_error")
        encoded = json.dumps(resp, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"

    out.write(encoded)
    out.flush()
    return exit_code_for_response(resp)


__all__ = [
    "DEFAULT_TIMEOUT_MS_ASR_ONLY", "DEFAULT_TIMEOUT_MS_WITH_REFINE",
    "EXIT_ERROR", "EXIT_INVALID", "EXIT_OK", "EXIT_SKIPPED",
    "MAX_AUDIO_BYTES", "MAX_CONTEXT_CHARS", "MAX_DURATION_SEC",
    "MAX_HOTWORDS", "MAX_REQUEST_ID_CHARS", "MAX_STDIN_BYTES",
    "MAX_TIMEOUT_MS", "MIN_TIMEOUT_MS", "SCHEMA_VERSION",
    "SUPPORTED_AUDIO_FORMATS", "cmd_transcribe", "exit_code_for_response",
    "transcribe_audio",
]
