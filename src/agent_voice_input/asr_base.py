"""Shared ASR error type, context/hotword/single-hop helpers, and ``BaseAsrProvider``.

Provides the provider-agnostic foundation imported by ``asr_doubao`` and ``asr_providers``:
- ``AsrError``: secret-redacted exception with retry classification metadata
- Context coercion, hotword projection, Whisper STT prompt composition, and single-hop echo stripping
- ``BaseAsrProvider``: unified HTTP send, deadline/pacer guard, cancellation, and retry loop
"""
from __future__ import annotations

from dataclasses import replace
import os
import random
import re
import time
from typing import Any, Callable, Mapping, Sequence

from .audio_proc import (
    SINGLE_HOP_MP3_MIN_WAV_BYTES,
    encode_wav_to_mp3_bytes,
)
from .cancel import (
    CancelToken,
    combine_cancel_check as _combine_cancel_check,
    sleep_cooperative as _sleep_cooperative,
)
from .config import (
    Config,
    CredentialItem,
    ProviderCredentials,
    is_forbidden_chatgpt_backend_api_url,
    redact_secrets,
)
from .hotwords import (
    HotwordEntry,
    HotwordsTable,
    dedupe_hotwords_ci,
    load_hotwords_table,
    order_stage1_entries,
    resolve_personal_hotwords_path,
)
from .hotwords_budget import (
    HOTWORDS_QUOTA_SPECS,
    STAGE2_HOTWORDS_MAX_CHARS,
    STAGE2_HOTWORDS_MAX_ITEMS,
    extract_vocab_block_stats,
    format_dynamic_tail_vocabulary,
    format_stage2_vocabulary_hints,
    project_stage1_hotwords,
)
from .http_retry import (
    _RATE_PACER,
    classify_http_failure,
    classify_http_response_rate_limit,
    compute_retry_delay,
    effective_max_retries_for_error,
)
from .http_transport import (
    HttpRequest,
    HttpResponse,
    HttpTransport,
    classify_transport_error,
    classify_transport_reason,
    make_urllib_http_transport,
    urllib_http_transport,
)
from .llm_common import (
    MAX_ASR_RETRY_REASONS,
    AsrContext,
    AsrResult,
    _ASR_RETRY_REASON_MAX_LEN,
    _HTTP_STATUS_RETRY_REASON_RE,
    _KNOWN_JSON_ERROR_NUMERIC_CODES,
    _KNOWN_JSON_ERROR_TOKENS,
    _VALID_ASR_RETRY_REASONS,
    cap_asr_retry_reasons,
    sanitize_asr_retry_reason,
    strip_lenticular_artifacts,
)
from .prompts import strip_vocabulary_hints_echo

_ASR_RETRY_REASON_NON_SAFE_RE = re.compile(r"[^a-z0-9_]+")


def _extract_safe_json_error_token(
    raw: Any,
    *,
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
    extra_secrets: Sequence[str] = (),
) -> str:
    if isinstance(raw, bool) or raw is None:
        return ""
    if isinstance(raw, int):
        s = str(raw)
        return s if s in _KNOWN_JSON_ERROR_NUMERIC_CODES else ""
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s or len(s) > 48 or "://" in s:
        return ""
    if redact_secrets(s, env, cfg=cfg, extra_secrets=extra_secrets) != s:
        return ""
    if s in _KNOWN_JSON_ERROR_NUMERIC_CODES:
        return s
    tok = _ASR_RETRY_REASON_NON_SAFE_RE.sub("_", s.lower()).strip("_")
    if tok in _KNOWN_JSON_ERROR_TOKENS:
        return tok
    return ""


def _classify_http_retry_reason(
    status: int,
    data: Mapping[str, Any] | None = None,
    *,
    non_json: bool = False,
    api_code: str = "",
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
    extra_secrets: Sequence[str] = (),
) -> str:
    """Return a short, prose-free, secret-safe retry-reason tag for an HTTP/JSON failure."""
    st = int(status)
    if st != 200:
        return f"http_{st}" if 400 <= st <= 599 else "http_error"
    if non_json:
        return "http_200_non_json"
    candidates: list[Any] = [api_code] if api_code else []
    if isinstance(data, Mapping):
        raw_err = data.get("error")
        choices = data.get("choices")
        c0 = (
            choices[0]
            if isinstance(choices, list) and choices and isinstance(choices[0], Mapping)
            else {}
        )
        if not raw_err and isinstance(c0.get("error"), Mapping):
            raw_err = c0.get("error")
        if isinstance(raw_err, Mapping):
            meta = raw_err.get("metadata")
            candidates.extend(
                (
                    raw_err.get("code"),
                    raw_err.get("status"),
                    raw_err.get("type"),
                    meta.get("error_type") if isinstance(meta, Mapping) else None,
                )
            )
        if data.get("code") is not None:
            candidates.append(data.get("code"))
        if str(c0.get("finish_reason") or "").strip().lower() == "error":
            candidates.append("finish_error")
    for cand in candidates:
        tok = _extract_safe_json_error_token(
            cand, env=env, cfg=cfg, extra_secrets=extra_secrets
        )
        if tok:
            return f"json_error_{tok}"
    return "json_error"


def _format_asr_retry_reason(err: AsrError) -> str:
    """Extract a safe bounded retry-reason tag from ``AsrError`` without reading free-form message text."""
    tag = sanitize_asr_retry_reason(getattr(err, "retry_reason", ""))
    if tag:
        return tag
    rkind = str(getattr(err, "retry_kind", "") or "").strip().lower()
    if rkind in ("rate_limit", "transient", "never"):
        return f"retry_{rkind}"
    return "retry_unknown"


def append_asr_retry_reason(reasons: list[str], err: AsrError) -> None:
    """Append a bounded redacted retry reason for ``err`` up to ``MAX_ASR_RETRY_REASONS``."""
    if len(reasons) >= MAX_ASR_RETRY_REASONS:
        return
    reasons.append(_format_asr_retry_reason(err))


class AsrError(RuntimeError):
    """Redacted ASR provider error (suppresses upstream cause/context chains)."""

    def __init__(
        self,
        message: str,
        *,
        env: Mapping[str, str] | None = None,
        cfg: Config | None = None,
        extra_secrets: Sequence[str] = (),
        retry_kind: str = "never",
        retry_after_sec: float | None = None,
        is_concurrency_limit: bool = False,
        retries_used: int = 0,
        retry_reason: str = "",
        retry_reasons: Sequence[str] = (),
        rate_limit_noted: bool = False,
        request_sent: bool = True,
    ) -> None:
        safe = redact_secrets(message, env, cfg=cfg, extra_secrets=extra_secrets)
        super().__init__(safe)
        self.retry_kind = retry_kind
        self.retry_after_sec = retry_after_sec
        self.is_concurrency_limit = is_concurrency_limit
        self.retries_used = max(0, int(retries_used))
        self.retry_reason = sanitize_asr_retry_reason(
            retry_reason, env=env, cfg=cfg, extra_secrets=extra_secrets
        )
        self.retry_reasons = cap_asr_retry_reasons(retry_reasons)
        self.rate_limit_noted = bool(rate_limit_noted)
        self.request_sent = bool(request_sent)
        self.__cause__ = None
        self.__context__ = None
        self.__suppress_context__ = True


class AsrRechunkRequiredError(AsrError):
    """Signal that uncompressed WAV fallback audio exceeds the provider's safe chunk ceiling."""

    def __init__(self, max_chunk_sec: float, message: str = "", **kwargs: Any) -> None:
        self.max_chunk_sec = float(max_chunk_sec)
        msg = (
            message
            or f"audio exceeds uncompressed WAV fallback limit ({self.max_chunk_sec:.0f}s); re-chunking required"
        )
        kwargs.setdefault("retry_kind", "never")
        kwargs.setdefault("request_sent", False)
        super().__init__(msg, **kwargs)



def _load_personal_hotwords_snapshot(
    env: Mapping[str, str] | None = None,
) -> HotwordsTable:
    """Load the single personal hotwords table snapshot for ``env``."""
    hw_path = resolve_personal_hotwords_path(env)
    if hw_path is None:
        return HotwordsTable(path=None, exists=False)
    return load_hotwords_table(hw_path, env=env)


def _clean_hotword_tuple(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, str):
        s = raw.strip()
        return (s,) if s else ()
    return tuple(dedupe_hotwords_ci([str(w).strip() for w in raw if str(w).strip()]))


def _has_any_hotwords(ctx: AsrContext) -> bool:
    return bool(
        ctx.hotwords
        or ctx.personal_hotwords
        or ctx.dynamic_hotwords
        or ctx.builtin_hotwords
    )


def _coerce_context(
    ctx: AsrContext | Mapping[str, Any] | None,
    *,
    env: Mapping[str, str] | None = None,
    personal_table: HotwordsTable | None = None,
) -> AsrContext:
    if ctx is None:
        table = (
            personal_table
            if personal_table is not None
            else _load_personal_hotwords_snapshot(env)
        )
        p_terms = tuple(e.term for e in order_stage1_entries(table.entries))
        return AsrContext(
            hotwords=list(p_terms),
            manual_hotwords_loaded=True,
            personal_hotwords=p_terms,
            dynamic_hotwords=(),
            builtin_hotwords=(),
            hotwords_bucketed=True,
        )
    if isinstance(ctx, AsrContext):
        eff_mode = (ctx.mode or "agent").strip().lower() or "agent"
        clean_blocks = tuple(str(b) for b in (ctx.context_blocks or ()) if str(b).strip())
        if ctx.manual_hotwords_loaded:
            if ctx.hotwords_bucketed:
                p_hw = tuple(dedupe_hotwords_ci(ctx.personal_hotwords))
                d_hw = () if eff_mode == "general" else tuple(dedupe_hotwords_ci(ctx.dynamic_hotwords))
                b_hw = () if eff_mode == "general" else tuple(dedupe_hotwords_ci(ctx.builtin_hotwords))
                merged_words = (
                    dedupe_hotwords_ci(ctx.hotwords)
                    if ctx.hotwords
                    else dedupe_hotwords_ci([*p_hw, *d_hw, *b_hw])
                )
                return replace(
                    ctx,
                    hotwords=merged_words,
                    git_status=ctx.git_status or "",
                    dialog_text=ctx.dialog_text or "",
                    context_blocks=clean_blocks,
                    git_block=ctx.git_block or "",
                    mode=eff_mode,
                    single_hop_prepared=bool(ctx.single_hop_prepared),
                    manual_hotwords_loaded=True,
                    personal_hotwords=p_hw,
                    dynamic_hotwords=d_hw,
                    builtin_hotwords=b_hw,
                    hotwords_bucketed=True,
                    tail_vocabulary="" if eff_mode == "general" else ctx.tail_vocabulary,
                )
            return replace(
                ctx,
                hotwords=dedupe_hotwords_ci(ctx.hotwords),
                git_status=ctx.git_status or "",
                dialog_text=ctx.dialog_text or "",
                context_blocks=clean_blocks,
                git_block=ctx.git_block or "",
                mode=eff_mode,
                single_hop_prepared=bool(ctx.single_hop_prepared),
                manual_hotwords_loaded=True,
            )

        table = (
            personal_table
            if personal_table is not None
            else _load_personal_hotwords_snapshot(env)
        )
        file_terms = tuple(e.term for e in order_stage1_entries(table.entries))
        if ctx.hotwords_bucketed:
            p_hw = tuple(dedupe_hotwords_ci([*file_terms, *ctx.personal_hotwords]))
            d_hw = () if eff_mode == "general" else tuple(dedupe_hotwords_ci(ctx.dynamic_hotwords))
            b_hw = () if eff_mode == "general" else tuple(dedupe_hotwords_ci(ctx.builtin_hotwords))
            merged_words = dedupe_hotwords_ci([*p_hw, *d_hw, *b_hw])
            return replace(
                ctx,
                hotwords=merged_words,
                git_status=ctx.git_status or "",
                dialog_text=ctx.dialog_text or "",
                context_blocks=clean_blocks,
                git_block=ctx.git_block or "",
                mode=eff_mode,
                single_hop_prepared=bool(ctx.single_hop_prepared),
                manual_hotwords_loaded=True,
                personal_hotwords=p_hw,
                dynamic_hotwords=d_hw,
                builtin_hotwords=b_hw,
                hotwords_bucketed=True,
            )

        raw_words = dedupe_hotwords_ci(ctx.hotwords)
        if file_terms:
            if eff_mode == "general":
                p_hw = tuple(dedupe_hotwords_ci([*file_terms, *raw_words]))
                d_hw = ()
            else:
                p_hw = file_terms
                d_hw = tuple(raw_words)
            merged_words = dedupe_hotwords_ci([*p_hw, *d_hw])
            return replace(
                ctx,
                hotwords=merged_words,
                git_status=ctx.git_status or "",
                dialog_text=ctx.dialog_text or "",
                context_blocks=clean_blocks,
                git_block=ctx.git_block or "",
                mode=eff_mode,
                single_hop_prepared=bool(ctx.single_hop_prepared),
                manual_hotwords_loaded=True,
                personal_hotwords=p_hw,
                dynamic_hotwords=d_hw,
                builtin_hotwords=(),
                hotwords_bucketed=True,
            )
        if raw_words:
            return replace(
                ctx,
                hotwords=raw_words,
                git_status=ctx.git_status or "",
                dialog_text=ctx.dialog_text or "",
                context_blocks=clean_blocks,
                git_block=ctx.git_block or "",
                mode=eff_mode,
                single_hop_prepared=bool(ctx.single_hop_prepared),
                manual_hotwords_loaded=True,
                hotwords_bucketed=False,
            )
        return replace(
            ctx,
            hotwords=[],
            git_status=ctx.git_status or "",
            dialog_text=ctx.dialog_text or "",
            context_blocks=clean_blocks,
            git_block=ctx.git_block or "",
            mode=eff_mode,
            single_hop_prepared=bool(ctx.single_hop_prepared),
            manual_hotwords_loaded=True,
            personal_hotwords=(),
            dynamic_hotwords=(),
            builtin_hotwords=(),
            hotwords_bucketed=True,
        )
    if isinstance(ctx, Mapping):
        raw_hw = ctx.get("hotwords") or []
        hw_list = [str(w).strip() for w in raw_hw if str(w).strip()]
        p_in = _clean_hotword_tuple(ctx.get("personal_hotwords"))
        d_in = _clean_hotword_tuple(ctx.get("dynamic_hotwords"))
        b_in = _clean_hotword_tuple(ctx.get("builtin_hotwords"))
        has_bucket_flag = "hotwords_bucketed" in ctx
        bucketed = (
            bool(ctx.get("hotwords_bucketed"))
            if has_bucket_flag
            else bool(p_in or d_in or b_in)
        )
        raw_blocks = ctx.get("context_blocks") or ()
        blk_tuple = (
            (str(raw_blocks),)
            if isinstance(raw_blocks, str) and raw_blocks.strip()
            else tuple(str(b) for b in raw_blocks if str(b).strip())
        )
        raw_gh = ctx.get("general_history") or ()
        gh_tuple = (
            (str(raw_gh),)
            if isinstance(raw_gh, str) and raw_gh.strip()
            else tuple(str(b) for b in raw_gh if str(b).strip())
        )
        as_dc = AsrContext(
            hotwords=hw_list,
            git_status=str(ctx.get("git_status") or ""),
            dialog_text=str(ctx.get("dialog_text") or ""),
            context_blocks=blk_tuple,
            git_block=str(ctx.get("git_block") or ""),
            mode=str(ctx.get("mode") or "agent").strip().lower() or "agent",
            single_hop_prepared=bool(ctx.get("single_hop_prepared", False)),
            manual_hotwords_loaded=bool(ctx.get("manual_hotwords_loaded", False)),
            personal_hotwords=p_in,
            dynamic_hotwords=d_in,
            builtin_hotwords=b_in,
            hotwords_bucketed=bucketed,
            tail_vocabulary=(
                str(ctx.get("tail_vocabulary"))
                if ctx.get("tail_vocabulary") is not None
                else None
            ),
            session_key=str(ctx.get("session_key") or ""),
            general_app_bucket=str(ctx.get("general_app_bucket") or ""),
            origin_drifted=bool(ctx.get("origin_drifted", False)),
            isolate_session=bool(ctx.get("isolate_session", False)),
            allow_fast=bool(ctx.get("allow_fast", True)),
            general_history=gh_tuple,
        )
        return _coerce_context(as_dc, env=env, personal_table=personal_table)
    raise TypeError(f"unsupported context type: {type(ctx).__name__}")



def _is_vocab_hints_block(block: str) -> bool:
    return block.lstrip().startswith("<vocabulary_hints")


def _extract_vocab_block_stats(blocks: Sequence[str]) -> tuple[set[str], int, int]:
    """Extract lowercase canonical terms and consumed item/char counts from leading ``<vocabulary_hints>`` blocks."""
    return extract_vocab_block_stats(blocks)


def _resolve_single_hop_snapshot(
    raw_context: AsrContext | Mapping[str, Any] | None,
    *,
    env: Mapping[str, str] | None = None,
) -> HotwordsTable | None:
    """Load personal hotwords at most once per single-hop request (skip disk read if already prepared)."""
    if isinstance(raw_context, AsrContext):
        loaded = bool(raw_context.manual_hotwords_loaded)
        prepared = bool(raw_context.single_hop_prepared)
        blocks: Sequence[str] = raw_context.context_blocks or ()
    elif isinstance(raw_context, Mapping):
        loaded = bool(raw_context.get("manual_hotwords_loaded", False))
        prepared = bool(raw_context.get("single_hop_prepared", False))
        raw_blocks = raw_context.get("context_blocks") or ()
        blocks = (raw_blocks,) if isinstance(raw_blocks, str) else tuple(str(b) for b in raw_blocks)
    else:
        loaded = False
        prepared = False
        blocks = ()
    if loaded and (prepared or any(_is_vocab_hints_block(b) for b in blocks)):
        return None
    return _load_personal_hotwords_snapshot(env)


def _format_single_hop_tail_vocabulary(
    ctx: AsrContext,
    blocks: Sequence[str],
    *,
    manual_entries: Sequence[HotwordEntry] = (),
) -> str:
    """Render remaining dynamic context terms outside Block 0 within the 350-item / 3,000-char budget.

    Prefers precomputed ``ctx.tail_vocabulary`` (distinguishing ``None`` from ``""``) when available,
    never mixing ``builtin_hotwords`` or overflows from ``personal_hotwords`` into the tail list.
    """
    if (ctx.mode or "agent").strip().lower() == "general":
        return ""
    if ctx.tail_vocabulary is not None:
        return ctx.tail_vocabulary
    vocab_blk = "\n".join(b for b in blocks if _is_vocab_hints_block(b))
    raw_dyn: Sequence[str] = ctx.dynamic_hotwords if ctx.hotwords_bucketed else ctx.hotwords
    return format_dynamic_tail_vocabulary(
        raw_dyn,
        mode=ctx.mode or "agent",
        vocabulary_block=vocab_blk,
        manual_entries=manual_entries,
        personal_hotwords=ctx.personal_hotwords,
        max_items=STAGE2_HOTWORDS_MAX_ITEMS,
        max_chars=STAGE2_HOTWORDS_MAX_CHARS,
        include_prefix_in_char_budget=False,
    )


_LITERAL_EMPTY_QUOTES = frozenset({'""', "''", "“”", "‘’", "``"})
_TAIL_VOCAB_PREFIX = "additional context terms (read-only):"
_SKILLS_REF_PREFIX = "skills (spelling reference only):"


def _extract_skills_reference_line(text: str) -> str:
    """Return the first ``skills (spelling reference only): ...`` line sent inside a git/context block."""
    if not text or _SKILLS_REF_PREFIX not in text.lower():
        return ""
    for ln in text.splitlines():
        s = ln.strip()
        if s.lower().startswith(_SKILLS_REF_PREFIX):
            return s
    return ""


def _line_echoes_sent_protocol_list(line: str, sent_line: str, prefix: str) -> bool:
    """Return True only when ``line`` starts with ``prefix`` AND its items are a verbatim/subset echo of ``sent_line``."""
    if not sent_line:
        return False
    s = line.strip()
    if not s.lower().startswith(prefix):
        return False
    line_body = s[len(prefix) :].strip()
    sent_s = sent_line.strip()
    sent_body = sent_s[len(prefix) :].strip() if sent_s.lower().startswith(prefix) else sent_s
    if not line_body:
        return False
    if line_body.lower() == sent_body.lower():
        return True
    sent_terms = {t.strip().lower() for t in re.split(r"[,，]", sent_body) if t.strip()}
    if not sent_terms:
        return False
    line_terms = [t.strip().lower() for t in re.split(r"[,，]", line_body) if t.strip()]
    return bool(line_terms) and all(tok in sent_terms for tok in line_terms)


def _strip_single_hop_protocol_list_echoes(
    text: str, *, sent_tail_vocab: str = "", sent_skills_line: str = ""
) -> str:
    """Strip standalone lines that echo the exact/subset sent dynamic tail vocabulary or skills list."""
    if not text or (not sent_tail_vocab and not sent_skills_line):
        return text
    low = text.lower()
    check_tail = bool(sent_tail_vocab) and _TAIL_VOCAB_PREFIX in low
    check_skills = bool(sent_skills_line) and _SKILLS_REF_PREFIX in low
    if not check_tail and not check_skills:
        return text
    kept: list[str] = []
    for ln in text.splitlines():
        if check_tail and _line_echoes_sent_protocol_list(ln, sent_tail_vocab, _TAIL_VOCAB_PREFIX):
            continue
        if check_skills and _line_echoes_sent_protocol_list(ln, sent_skills_line, _SKILLS_REF_PREFIX):
            continue
        kept.append(ln)
    return "\n".join(kept).strip()


def _normalize_single_hop_text(
    raw: str,
    *,
    strip_vocab_echo: bool = True,
    sent_tail_vocab: str = "",
    sent_skills_line: str = "",
    strip_tail_vocab_echo: bool | None = None,
) -> str:
    cleaned = strip_lenticular_artifacts(raw)
    if strip_vocab_echo:
        cleaned = strip_vocabulary_hints_echo(cleaned)
    eff_tail = "" if strip_tail_vocab_echo is False else sent_tail_vocab
    if eff_tail or sent_skills_line:
        cleaned = _strip_single_hop_protocol_list_echoes(
            cleaned,
            sent_tail_vocab=eff_tail,
            sent_skills_line=sent_skills_line,
        )
    cleaned = cleaned.strip()
    return "" if cleaned in _LITERAL_EMPTY_QUOTES else cleaned


def _prepare_single_hop_audio(
    wav_bytes: bytes,
    *,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = 15.0,
    bitrate_kbps: int = 64,
    env: Mapping[str, str] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
) -> tuple[bytes, str]:
    if len(wav_bytes) >= SINGLE_HOP_MP3_MIN_WAV_BYTES:
        mp3_bytes = encode_wav_to_mp3_bytes(
            wav_bytes,
            ffmpeg_bin=ffmpeg_bin,
            timeout_sec=timeout_sec,
            bitrate_kbps=bitrate_kbps,
            env=env,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
        )
        if mp3_bytes is not None:
            return mp3_bytes, "mp3"
    return wav_bytes, "wav"


STT_UPLOAD_MP3_BITRATE_KBPS: int = 32
OPENAI_STT_MP3_MIN_WAV_BYTES: int = 480_000


def _prepare_stt_upload_audio(
    wav_bytes: bytes,
    *,
    min_wav_bytes: int = 0,
    bitrate_kbps: int = STT_UPLOAD_MP3_BITRATE_KBPS,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = 15.0,
    env: Mapping[str, str] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
) -> tuple[bytes, str]:
    """Pre-compress STT upload WAV to mono MP3 (default 32 kbps) when eligible; silently fall back to WAV."""
    if wav_bytes and len(wav_bytes) >= min_wav_bytes:
        mp3_bytes = encode_wav_to_mp3_bytes(
            wav_bytes,
            ffmpeg_bin=ffmpeg_bin,
            timeout_sec=timeout_sec,
            bitrate_kbps=bitrate_kbps,
            env=env,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
        )
        if mp3_bytes is not None:
            return mp3_bytes, "mp3"
    return wav_bytes, "wav"


def _prepare_openrouter_stt_audio(
    wav_bytes: bytes,
    *,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = 15.0,
    env: Mapping[str, str] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
) -> tuple[bytes, str]:
    """Pre-compress OpenRouter /audio/transcriptions WAV to 32 kbps mono MP3 when ffmpeg is available."""
    return _prepare_stt_upload_audio(
        wav_bytes,
        min_wav_bytes=0,
        bitrate_kbps=STT_UPLOAD_MP3_BITRATE_KBPS,
        ffmpeg_bin=ffmpeg_bin,
        timeout_sec=timeout_sec,
        env=env,
        is_cancelled=is_cancelled,
        cancel_token=cancel_token,
    )


def effective_single_hop_timeout_sec(configured_sec: float, wav_bytes: bytes) -> float:
    """Scale single-hop timeout for >60s audio while preserving explicit short timeouts."""
    base = max(0.005, float(configured_sec))
    audio_sec = max(0.0, (len(wav_bytes) - 44) / 32000.0)
    if base < 10.0 or audio_sec <= 60.0:
        return base
    return max(base, 60.0 + audio_sec * 0.25)



def _compose_context_text_with_kept(
    ctx: AsrContext,
    max_chars: int,
    *,
    include_hotwords: bool = True,
    max_dialog_chars: int | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Compose prioritized context text (hotwords -> git status -> dialog tail) and return kept hotwords."""
    if max_chars <= 0:
        return "", ()
    section_sep = "\n\n"
    sections: list[str] = []
    used = 0
    kept_terms: tuple[str, ...] = ()

    if include_hotwords and _has_any_hotwords(ctx):
        spec = HOTWORDS_QUOTA_SPECS["dashscope"]
        hw_prefix = "常用技术术语：\n"
        ds_hw_limit = spec.max_chars or 1800
        hw_cap = max(16, min(ds_hw_limit, max(64, max_chars // 2) - len(hw_prefix)))
        hw_budget = project_stage1_hotwords(ctx, "dashscope", max_chars=hw_cap)
        if hw_budget.kept:
            kept_terms = tuple(hw_budget.kept)
            hw_str = hw_prefix + spec.separator.join(hw_budget.kept)
            sections.append(hw_str)
            used = len(hw_str)

    git_text = ctx.git_status.strip()
    if git_text:
        sep_len = len(section_sep) if sections else 0
        if used + sep_len < max_chars - 40:
            git_budget = min(600, max_chars - used - sep_len - 20)
            git_body = git_text[:git_budget]
            git_sec = f"工作区变更文件：\n{git_body}"
            sections.append(git_sec)
            used += sep_len + len(git_sec)

    clean_dialog = strip_lenticular_artifacts(ctx.dialog_text).strip()
    if clean_dialog:
        sep_len = len(section_sep) if sections else 0
        if used + sep_len < max_chars - 20:
            prefix = "最近对话参考（仅借用专有名词，勿输出参考中的括号标记）：\n"
            rem = max_chars - used - sep_len - len(prefix)
            if max_dialog_chars is not None:
                rem = min(rem, max(0, int(max_dialog_chars)))
            if rem > 0:
                tail = clean_dialog[-rem:]
                sections.append(prefix + tail)

    combined = section_sep.join(sections).strip()
    if len(combined) > max_chars:
        combined = combined[:max_chars]
    return combined, kept_terms


def _compose_context_text(
    ctx: AsrContext,
    max_chars: int,
    *,
    include_hotwords: bool = True,
    max_dialog_chars: int | None = None,
) -> str:
    """Compose prioritized context text (hotwords -> git status -> dialog tail) within budget."""
    combined, _ = _compose_context_text_with_kept(
        ctx,
        max_chars,
        include_hotwords=include_hotwords,
        max_dialog_chars=max_dialog_chars,
    )
    return combined


def _compose_single_hop_unprepared_parts(
    ctx: AsrContext,
    max_chars: int = 16000,
    *,
    manual_entries: Sequence[HotwordEntry] = (),
) -> tuple[str, str, str]:
    """Return ``(vocab_block_0, session_context_body, tail_dynamic_terms)`` aligned with prepared layout."""
    vocab_source: Sequence[HotwordEntry | str] = (
        manual_entries if manual_entries else ctx.personal_hotwords
    )
    vocab_blk = format_stage2_vocabulary_hints(vocab_source)
    tail_vocab = _format_single_hop_tail_vocabulary(
        ctx, [vocab_blk] if vocab_blk else [], manual_entries=manual_entries
    )
    rem = max(0, max_chars - (len(vocab_blk) + 2 if vocab_blk else 0))
    ctx_body = _compose_context_text(ctx, max_chars=rem, include_hotwords=False)
    return vocab_blk, ctx_body, tail_vocab


def _compose_stt_prompt_text(
    ctx: AsrContext, max_chars: int = 2000, *, include_hotwords: bool = True
) -> str:
    """Compose Whisper-compatible STT ``prompt`` with high-priority ``hotwords`` at the END.

    Whisper-family ``/audio/transcriptions`` decoders retain only the trailing ~224 tokens
    of ``prompt``; placing ``hotwords`` last prevents background dialog/git text from
    pushing key vocabulary out of the decoder window. When ``include_hotwords=False``
    (e.g., OpenAI ``gpt-transcribe`` sending native ``keywords[]``), only concise workspace
    and recent-dialogue context is included.
    """
    if max_chars <= 0:
        return ""
    hw_str = ""
    if include_hotwords and _has_any_hotwords(ctx):
        hw_prefix = "常用技术术语："
        hw_cap = max(16, min(360, max(64, max_chars // 2)) - len(hw_prefix))
        hw_budget = project_stage1_hotwords(ctx, "whisper", max_chars=hw_cap)
        if hw_budget.kept:
            # Select head-first (highest-priority manual terms first), then place reversed at prompt tail
            # so #1 highest-priority term sits at the rightmost end of Whisper's ~224-token tail window.
            hw_str = hw_prefix + "、".join(reversed(hw_budget.kept))

    reserved = (len(hw_str) + 1) if hw_str else 0
    bg_budget = max(0, max_chars - reserved)
    bg_sections: list[str] = []
    used = 0

    if ctx.git_status.strip() and bg_budget >= 40:
        git_cap = min(600, bg_budget - 20)
        if git_cap > 0:
            git_sec = f"工作区变更文件：\n{ctx.git_status.strip()[:git_cap]}"
            bg_sections.append(git_sec)
            used += len(git_sec) + 1

    clean_dialog = strip_lenticular_artifacts(ctx.dialog_text).strip()
    if clean_dialog and used < bg_budget - 20:
        prefix = "最近对话参考：\n"
        rem = bg_budget - used - len(prefix)
        if rem > 0:
            bg_sections.append(prefix + clean_dialog[-rem:])

    sections = [*bg_sections, *([hw_str] if hw_str else [])]
    combined = "\n".join(sections).strip()
    if len(combined) > max_chars:
        combined = combined[-max_chars:]
    return combined



class BaseAsrProvider:
    provider_name: str = "base"
    single_hop: bool = False
    supports_general_history: bool = False
    reports_used_prior_session: bool = False
    max_chunk_sec: float | None = None
    max_chunk_concurrency: int | None = None

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials,
        *,
        env: Mapping[str, str] | None = None,
        transport: HttpTransport | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
    ) -> None:
        self.cfg = cfg
        self.creds = creds
        self.env = os.environ if env is None else env
        self.transport = transport or (
            make_urllib_http_transport(self.env) if env is not None else urllib_http_transport
        )
        self.clock_fn = clock_fn
        self.sleep_fn = sleep_fn
        self.rand_fn = rand_fn

    def _fail(
        self,
        msg: str,
        extra_secrets: Sequence[str] = (),
        *,
        retry_kind: str = "never",
        retry_after_sec: float | None = None,
        is_concurrency_limit: bool = False,
        retries_used: int = 0,
        retry_reason: str = "",
        retry_reasons: Sequence[str] = (),
        rate_limit_noted: bool = False,
        request_sent: bool = True,
    ) -> AsrError:
        secrets = [*self.creds.all_secret_values(), *extra_secrets]
        return AsrError(
            msg,
            env=self.env,
            cfg=self.cfg,
            extra_secrets=secrets,
            retry_kind=retry_kind,
            retry_after_sec=retry_after_sec,
            is_concurrency_limit=is_concurrency_limit,
            retries_used=retries_used,
            retry_reason=retry_reason,
            retry_reasons=retry_reasons,
            rate_limit_noted=rate_limit_noted,
            request_sent=request_sent,
        )

    def _fail_http(
        self,
        msg: str,
        resp: HttpResponse,
        data: Mapping[str, Any] | None = None,
        extra_secrets: Sequence[str] = (),
        *,
        provider: str | None = None,
        non_json: bool = False,
        api_code: str = "",
        api_msg: str = "",
    ) -> AsrError:
        eff_api_msg = api_msg
        if non_json and not eff_api_msg and resp.body:
            eff_api_msg = resp.text().strip()
        rkind, rafter, is_conc = classify_http_failure(
            provider or self.provider_name,
            resp.status,
            resp.headers,
            data,
            non_json=non_json,
            api_code=api_code,
            api_msg=eff_api_msg,
        )
        secrets = [*self.creds.all_secret_values(), *extra_secrets]
        rreason = _classify_http_retry_reason(
            resp.status,
            data,
            non_json=non_json,
            api_code=api_code,
            env=self.env,
            cfg=self.cfg,
            extra_secrets=secrets,
        )
        return self._fail(
            msg,
            extra_secrets=extra_secrets,
            retry_kind=rkind,
            retry_after_sec=rafter,
            is_concurrency_limit=is_conc,
            retry_reason=rreason,
            rate_limit_noted=bool(getattr(resp, "rate_limit_noted", False)),
        )

    def _safe_excerpt(
        self, raw_text: str, extra_secrets: Sequence[str] = (), *, limit: int = 240
    ) -> str:
        """Redact FULL text first before slicing so credentials spanning ``limit`` never leak."""
        secrets = [*self.creds.all_secret_values(), *extra_secrets]
        redacted = redact_secrets(raw_text, self.env, cfg=self.cfg, extra_secrets=secrets)
        return redacted[:limit]

    def _resolve_deadline(
        self,
        eff_timeout: float,
        deadline: float | None,
        *,
        stage: str,
        extra_secrets: Sequence[str] = (),
    ) -> tuple[float, float]:
        """Return ``(now, eff_deadline)`` enforcing an optional caller-supplied absolute deadline."""
        now = self.clock_fn()
        if deadline is not None:
            if now >= deadline:
                raise self._fail(
                    f"{self.provider_name} {stage} timed out before request",
                    extra_secrets=extra_secrets,
                    retry_kind="never",
                    retry_reason="budget_timeout",
                    request_sent=False,
                )
            return now, min(deadline, now + eff_timeout)
        return now, now + eff_timeout

    def _precompress_stt_audio(
        self,
        wav_bytes: bytes,
        *,
        min_wav_bytes: int,
        stage: str,
        eff_timeout: float,
        deadline: float | None,
        extra_secrets: Sequence[str],
        is_cancelled: Callable[[], bool] | None,
        cancel_token: CancelToken | None,
        prepare_fn: Callable[..., tuple[bytes, str]] | None = None,
    ) -> tuple[bytes, str, bool]:
        """Run deadline- and cancel-bounded 32 kbps MP3 pre-compression for STT uploads."""
        if len(wav_bytes) < min_wav_bytes:
            return wav_bytes, "wav", False
        pre_budget = (
            max(0.0, deadline - self.clock_fn()) if deadline is not None else eff_timeout
        )
        if deadline is not None and pre_budget <= 0.0:
            raise self._fail(
                f"{self.provider_name} {stage} timed out before audio pre-compression",
                extra_secrets=extra_secrets,
                retry_kind="never",
                retry_reason="budget_timeout",
                request_sent=False,
            )
        audio_bytes, audio_fmt = (prepare_fn or _prepare_stt_upload_audio)(
            wav_bytes,
            timeout_sec=min(15.0, max(0.005, pre_budget)),
            env=self.env,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
        )
        if is_cancelled is not None and is_cancelled():
            return wav_bytes, "wav", True
        if deadline is not None and self.clock_fn() >= deadline:
            raise self._fail(
                f"{self.provider_name} {stage} timed out after audio pre-compression",
                extra_secrets=extra_secrets,
                retry_kind="never",
                retry_reason="budget_timeout",
                request_sent=False,
            )
        return audio_bytes, audio_fmt, False

    def _resolve_custom_or_vendor_key(
        self, vendor_item: CredentialItem | None, missing_hint: str
    ) -> CredentialItem:
        explicit_env = self.cfg.asr.api_key_env.strip()
        if explicit_env:
            if self.creds.asr_custom is None or not self.creds.asr_custom.value:
                raise self._fail(
                    f"configured asr.api_key_env {explicit_env!r} is not set or empty"
                )
            return self.creds.asr_custom
        if vendor_item is None or not vendor_item.value:
            raise self._fail(missing_hint)
        return vendor_item

    def _send(
        self,
        req: HttpRequest,
        extra_secrets: Sequence[str] = (),
        *,
        deadline: float | None = None,
        pacer_key: str = "",
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> HttpResponse:
        eff_tok = cancel_token if cancel_token is not None else req.cancel_token
        eff_cancelled = _combine_cancel_check(is_cancelled, eff_tok)
        if is_forbidden_chatgpt_backend_api_url(req.url):
            raise self._fail(
                "refusing forbidden chatgpt.com/backend-api/* URL",
                extra_secrets=extra_secrets,
                retry_kind="never",
                request_sent=False,
            )
        now = self.clock_fn()
        budget_sec = max(float(self.cfg.asr.timeout_sec), float(req.timeout_sec))
        logical_deadline = deadline if deadline is not None else (now + float(req.timeout_sec))
        if eff_cancelled is not None and eff_cancelled():
            raise self._fail(
                "ASR request cancelled",
                extra_secrets=extra_secrets,
                retry_kind="never",
                request_sent=False,
            )
        if now > logical_deadline:
            raise self._fail(
                f"ASR HTTP request timed out before send (budget={budget_sec:.2f}s)",
                extra_secrets=extra_secrets,
                retry_kind="never",
                request_sent=False,
            )
        sent = False
        try:
            with _RATE_PACER.guard(
                pacer_key,
                deadline=logical_deadline,
                clock_fn=self.clock_fn,
                sleep_fn=self.sleep_fn,
                is_cancelled=eff_cancelled,
                cancel_token=eff_tok,
            ) as pacer_waited:
                if eff_cancelled is not None and eff_cancelled():
                    raise self._fail(
                        "ASR request cancelled",
                        extra_secrets=extra_secrets,
                        retry_kind="never",
                        request_sent=False,
                    )
                now_send = self.clock_fn()
                if now_send > logical_deadline:
                    raise self._fail(
                        f"ASR HTTP request timed out before send (budget={budget_sec:.2f}s)",
                        extra_secrets=extra_secrets,
                        retry_kind="never",
                        request_sent=False,
                    )
                eff_req = req
                if eff_tok is not None and eff_req.cancel_token is None:
                    eff_req = replace(eff_req, cancel_token=eff_tok)
                rem_send = max(0.005, logical_deadline - now_send)
                if pacer_waited or rem_send < float(req.timeout_sec) - 0.02:
                    eff_req = replace(
                        eff_req,
                        timeout_sec=min(float(req.timeout_sec), rem_send),
                    )
                if self.clock_fn is time.monotonic and eff_req.deadline is None:
                    eff_req = replace(eff_req, deadline=logical_deadline)
                sent = True
                resp = self.transport(eff_req)
                if pacer_key:
                    is_rl, rl_after, rl_conc = classify_http_response_rate_limit(
                        self.provider_name, resp.status, resp.headers, resp.body
                    )
                    if is_rl:
                        _RATE_PACER.note_rate_limit(
                            pacer_key,
                            now=self.clock_fn(),
                            retry_after_sec=rl_after,
                            is_concurrency=rl_conc,
                        )
                        resp = replace(resp, rate_limit_noted=True)
        except AsrError:
            raise
        except Exception as exc:
            if eff_cancelled is not None and eff_cancelled():
                raise self._fail(
                    "ASR request cancelled",
                    extra_secrets=extra_secrets,
                    retry_kind="never",
                    request_sent=sent,
                ) from None
            rkind = classify_transport_error(exc) if sent else "never"
            rreason = classify_transport_reason(exc) if sent else ""
            raise self._fail(
                str(exc),
                extra_secrets=extra_secrets,
                retry_kind=rkind,
                retry_reason=rreason,
                request_sent=sent,
            ) from None

        if eff_cancelled is not None and eff_cancelled():
            raise self._fail(
                "ASR request cancelled",
                extra_secrets=extra_secrets,
                retry_kind="never",
            )
        if self.clock_fn() > logical_deadline + 1e-9:
            raise self._fail(
                f"ASR HTTP response exceeded timeout budget ({budget_sec:.2f}s)",
                extra_secrets=extra_secrets,
                retry_kind="transient",
                retry_reason="budget_timeout",
            )
        return resp

    def _maybe_backoff_before_retry(
        self,
        err: AsrError,
        *,
        retries_used: int,
        max_retries: int,
        deadline: float,
        pacer_key: str,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> bool:
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        if err.retry_kind not in ("rate_limit", "transient"):
            return False
        now = self.clock_fn()
        if err.retry_kind == "rate_limit" and not err.rate_limit_noted:
            _RATE_PACER.note_rate_limit(
                pacer_key,
                now=now,
                retry_after_sec=err.retry_after_sec,
                is_concurrency=err.is_concurrency_limit,
            )
            err.rate_limit_noted = True
        eff_max_retries = effective_max_retries_for_error(max_retries, err.retry_kind)
        if retries_used >= eff_max_retries:
            return False
        if eff_cancelled is not None and eff_cancelled():
            return False
        rem = deadline - now
        if rem <= 0.02:
            return False
        if err.retry_after_sec is not None and err.retry_after_sec >= rem:
            return False
        delay = compute_retry_delay(
            err.retry_kind,
            retries_used + 1,
            retry_after_sec=err.retry_after_sec,
            rand_fn=self.rand_fn,
        )
        if delay >= rem - 0.01:
            return False
        _sleep_cooperative(
            delay,
            sleep_fn=self.sleep_fn,
            is_cancelled=eff_cancelled,
            cancel_token=cancel_token,
        )
        if eff_cancelled is not None and eff_cancelled():
            return False
        if (deadline - self.clock_fn()) <= 0:
            return False
        return True

    def _execute_with_retry(
        self,
        *,
        deadline: float,
        pacer_key: str,
        is_cancelled: Callable[[], bool] | None,
        attempt_fn: Callable[[float], str],
        budget_sec: float | None = None,
        cancel_token: CancelToken | None = None,
        prior_retries_used: int = 0,
        retry_reasons_out: list[str] | None = None,
    ) -> tuple[str, int, bool]:
        """Run ``attempt_fn(rem_sec)`` with bounded retries; returns ``(text, retries_used, cancelled)``."""
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        prior = max(0, int(prior_retries_used))
        max_retries = max(0, int(self.cfg.asr.max_retries))
        eff_budget = float(self.cfg.asr.timeout_sec) if budget_sec is None else float(budget_sec)
        reasons = retry_reasons_out if retry_reasons_out is not None else []
        retries_used = 0
        retry_pending = False
        pending_err: AsrError | None = None
        while True:
            if eff_cancelled is not None and eff_cancelled():
                return "", retries_used, True
            raw_rem = deadline - self.clock_fn()
            rem = (
                eff_budget
                if (prior == 0 and not retry_pending and raw_rem >= eff_budget - 0.02)
                else max(0.005, raw_rem)
            )
            try:
                out = attempt_fn(rem)
                if retry_pending:
                    retries_used += 1
                    if pending_err is not None:
                        append_asr_retry_reason(reasons, pending_err)
                    retry_pending = False
                    pending_err = None
                if eff_cancelled is not None and eff_cancelled():
                    return "", retries_used, True
                return out, retries_used, False
            except AsrError as err:
                if retry_pending and err.request_sent:
                    retries_used += 1
                    if pending_err is not None:
                        append_asr_retry_reason(reasons, pending_err)
                retry_pending = False
                pending_err = None
                if eff_cancelled is not None and eff_cancelled():
                    return "", retries_used, True
                if not err.request_sent or not self._maybe_backoff_before_retry(
                    err,
                    retries_used=prior + retries_used,
                    max_retries=max_retries,
                    deadline=deadline,
                    pacer_key=pacer_key,
                    is_cancelled=eff_cancelled,
                    cancel_token=cancel_token,
                ):
                    if eff_cancelled is not None and eff_cancelled():
                        return "", retries_used, True
                    err.retries_used = prior + retries_used
                    err.retry_reasons = cap_asr_retry_reasons(reasons)
                    raise
                retry_pending = True
                pending_err = err

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | Mapping[str, Any] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> AsrResult:
        raise NotImplementedError

    def close(self) -> None:
        return None

