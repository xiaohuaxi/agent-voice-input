"""Pluggable cloud and local-compatible ASR providers and factory entry points.

Implements verified contracts for:
- ``dashscope``: Alibaba Bailian / DashScope dual-route (``compatible-mode`` for ``qwen3-asr-*``
  and native ``multimodal-generation`` for ``qwen-audio-*`` / ``fun-asr-*`` / ``paraformer*``)
- ``doubao``: Volcengine BigModel (implemented in ``asr_doubao.py``, wired via ``create_asr_provider``)
- ``deepseek``: official DeepSeek ``/v1/tools/asr`` dedicated STT multipart upload
- ``gemini``: native ``:generateContent`` single-hop audio + session context refinement
- ``openrouter`` / ``openai`` / ``groq`` / ``siliconflow`` / ``openai-compatible``:
  dual-protocol routing across dedicated STT (``/audio/transcriptions``) and multimodal
  single-hop chat audio (``/chat/completions`` with anti-hijacking sandwich prompt)
"""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import random
import re
import time
from typing import Any, Callable, Mapping, Sequence
import unicodedata
import uuid
import wave

from .asr_base import (
    OPENAI_STT_MP3_MIN_WAV_BYTES,
    AsrError,
    AsrRechunkRequiredError,
    BaseAsrProvider,
    _coerce_context,
    _compose_context_text_with_kept,
    _compose_single_hop_unprepared_parts,
    _compose_stt_prompt_text,
    _extract_skills_reference_line,
    _format_single_hop_tail_vocabulary,
    _has_any_hotwords,
    _is_vocab_hints_block,
    _normalize_single_hop_text,
    _prepare_openrouter_stt_audio,
    _prepare_single_hop_audio,
    _resolve_single_hop_snapshot,
    effective_single_hop_timeout_sec,
)
from . import audio_proc
from .asr_doubao import DoubaoAsrProvider
from .audio_proc import AudioError, SINGLE_HOP_MAX_CHUNK_SEC, SINGLE_HOP_MP3_MIN_WAV_BYTES
from .cancel import CancelToken, combine_cancel_check as _combine_cancel_check
from .config import (
    DASHSCOPE_COMPAT_BASE_URL,
    DASHSCOPE_NATIVE_MULTIMODAL_URL,
    OPENAI_DEFAULT_BASE_URL,
    VALID_ASR_PROVIDERS,
    Config,
    ConfigError,
    CredentialItem,
    ProviderCredentials,
    is_allowed_agy_audio_model,
    is_dashscope_native_multimodal_model,
    is_dashscope_omni_chat_model,
    is_gemini_native_url,
    is_openai_official_url,
    normalize_asr_provider,
    resolve_asr_api,
    resolve_credentials,
    resolve_deepseek_endpoint_url,
    select_asr_provider,
    validate_effort_value,
)
from .hotwords import (
    HotwordEntry,
    order_stage2_entries,
)
from .hotwords_budget import (
    format_stage2_vocabulary_hints,
    project_stage1_hotwords,
)
from .http_retry import (
    classify_http_error_category,
    extract_http_error_fields,
    format_http_error_summary,
    make_rate_pacer_key,
)
from .http_transport import (
    HttpRequest,
    HttpTransport,
    _is_loopback_url,
)
from .llm_common import (
    AsrContext,
    AsrResult,
    GEMINI_DEFAULT_BASE_URL,
    _EMPTY_USAGE,
    _GEMINI_BLOCKED_FINISH_REASONS,
    _TokenUsageTuple,
    _extract_audio_tokens,
    _extract_gemini_audio_tokens,
    _extract_gemini_usage,
    _extract_token_usage,
    _is_openai_reasoning_model,
    _missing_key_hint,
    _opt_int,
    apply_chat_effort_params,
    build_gemini_generation_config,
    extract_chat_choice_policy_block,
    extract_chat_message_text,
    extract_openai_compat_error,
    openrouter_cache_breakpoints,
    sanitize_gemini_block_reason,
    strip_lenticular_artifacts,
)
from .prompts import (
    SINGLE_HOP_GENERAL_SYSTEM_PROMPT,
    SINGLE_HOP_SYSTEM_PROMPT,
    SINGLE_HOP_TASK_REMINDER,
    append_extra_instructions,
)
from .refiner_agy import AgyAudioError, AgyRefiner
from .refiner_codex_cli import CodexCliAudioError, CodexCliRefiner, CodexRuntimeStatus
from .refiner_core import format_personal_dictation_chunk


# ---------------------------------------------------------------------------
# 1. Alibaba Bailian / DashScope (dashscope)
# ---------------------------------------------------------------------------


_DASH_RECITATION_WINDOW_TERMS = 8
_DASH_RECITATION_MIN_CHARS = 16
_DASH_RECITATION_MIN_RESCUE_BUDGET_SEC = 2.0


def _normalize_recitation_text(text: str) -> str:
    """Normalize text for hotword recitation checks (NFKC + casefold, drop spaces/punct/symbols)."""
    norm = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        ch
        for ch in norm
        if not ch.isspace() and unicodedata.category(ch)[0] not in ("P", "S")
    )


def _is_dashscope_hotword_recitation(output_text: str, kept_terms: Sequence[str]) -> bool:
    """Return True if output contains 8+ consecutive projected hotwords (>= 16 normalized chars)."""
    if not output_text or len(kept_terms) < _DASH_RECITATION_WINDOW_TERMS:
        return False
    norm_out = _normalize_recitation_text(output_text)
    if len(norm_out) < _DASH_RECITATION_MIN_CHARS:
        return False
    window: deque[str] = deque(maxlen=_DASH_RECITATION_WINDOW_TERMS)
    for term in kept_terms:
        nt = _normalize_recitation_text(term)
        if not nt:
            window.clear()
            continue
        window.append(nt)
        if len(window) == _DASH_RECITATION_WINDOW_TERMS:
            pattern = "".join(window)
            if len(pattern) >= _DASH_RECITATION_MIN_CHARS and pattern in norm_out:
                return True
    return False



DASHSCOPE_COMPAT_DEFAULT_URL = f"{DASHSCOPE_COMPAT_BASE_URL}/chat/completions"
DASHSCOPE_NATIVE_DEFAULT_URL = DASHSCOPE_NATIVE_MULTIMODAL_URL


def _resolve_dashscope_url(base_url: str, use_native: bool) -> str:
    b = base_url.strip().rstrip("/")
    if not b:
        return DASHSCOPE_NATIVE_DEFAULT_URL if use_native else DASHSCOPE_COMPAT_DEFAULT_URL
    if use_native:
        if b.endswith("/generation"):
            return b
        if "/compatible-mode" in b:
            host_root = b.split("/compatible-mode", 1)[0]
            return f"{host_root}/api/v1/services/aigc/multimodal-generation/generation"
        if b.endswith("/api/v1"):
            return f"{b}/services/aigc/multimodal-generation/generation"
        return f"{b}/api/v1/services/aigc/multimodal-generation/generation"
    if b.endswith("/chat/completions"):
        return b
    if b.endswith("/compatible-mode/v1"):
        return f"{b}/chat/completions"
    if b.endswith("/api/v1"):
        host_root = b[: -len("/api/v1")]
        return f"{host_root}/compatible-mode/v1/chat/completions"
    if b.endswith("/v1"):
        return f"{b}/chat/completions"
    return f"{b}/compatible-mode/v1/chat/completions"


class DashScopeAsrProvider(BaseAsrProvider):
    provider_name = "dashscope"
    supports_deadline = True

    def _require_key(self) -> CredentialItem:
        return self._resolve_custom_or_vendor_key(
            self.creds.dashscope,
            "missing DashScope API key (set DASHSCOPE_API_KEY, ALI_API_KEY, or API_KEY_ALI)",
        )

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | Mapping[str, Any] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
    ) -> AsrResult:
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        model = self.cfg.asr.effective_model("dashscope")
        if not wav_bytes:
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=model,
                latency_ms=0,
                is_single_hop_refined=False,
            )
        if deadline is not None and self.clock_fn() >= deadline:
            raise self._fail(
                "DashScope ASR timed out before request preparation",
                retry_kind="never",
                retry_reason="budget_timeout",
                request_sent=False,
            )
        cred = self._require_key()
        ctx = _coerce_context(context, env=self.env)
        # max_chars=3800 is the combined total budget for hotwords + git status (<=600) + dialog tail
        # (<=2000, trimmed further by remaining budget). 3800 // 2 - len("常用技术术语：\n") == 1892 >= 1800,
        # so DashScope's 1800-char hotword cap passes intact without prefix clipping.
        ctx_text, kept_terms = _compose_context_text_with_kept(
            ctx, max_chars=3800, max_dialog_chars=2000
        )
        use_native = is_dashscope_native_multimodal_model(model, self.cfg.asr.base_url)
        url = _resolve_dashscope_url(self.cfg.asr.base_url, use_native=use_native)
        headers = {
            "Authorization": f"Bearer {cred.value}",
            "Content-Type": "application/json",
        }
        pacer_key = make_rate_pacer_key(self.provider_name, url, cred.value)

        t0 = self.clock_fn()
        eff_timeout = float(self.cfg.asr.timeout_sec)
        audio_bytes, audio_fmt, pre_cancelled = self._precompress_stt_audio(
            wav_bytes,
            min_wav_bytes=SINGLE_HOP_MP3_MIN_WAV_BYTES,
            stage="transcribe",
            eff_timeout=eff_timeout,
            deadline=deadline,
            extra_secrets=(cred.value,),
            is_cancelled=eff_cancelled,
            cancel_token=cancel_token,
        )
        if pre_cancelled:
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=model,
                latency_ms=max(0, int(round((self.clock_fn() - t0) * 1000))),
                is_single_hop_refined=False,
            )
        mime_type = "audio/mpeg" if audio_fmt == "mp3" else "audio/wav"
        b64_audio = base64.b64encode(audio_bytes).decode("ascii")
        data_uri = f"data:{mime_type};base64,{b64_audio}"

        _, eff_deadline = self._resolve_deadline(
            eff_timeout, deadline, stage="transcribe", extra_secrets=(cred.value,)
        )
        route_fn = self._call_native_route if use_native else self._call_compat_route
        route_extra: dict[str, Any] = {"audio_fmt": audio_fmt} if use_native else {}
        retry_reasons: list[str] = []
        raw_text, retries_used, cancelled = self._execute_with_retry(
            deadline=eff_deadline,
            pacer_key=pacer_key,
            is_cancelled=eff_cancelled,
            cancel_token=cancel_token,
            retry_reasons_out=retry_reasons,
            attempt_fn=lambda rem: route_fn(
                url,
                headers,
                model,
                data_uri,
                ctx_text,
                cred.value,
                timeout_sec=rem,
                deadline=eff_deadline,
                pacer_key=pacer_key,
                is_cancelled=eff_cancelled,
                cancel_token=cancel_token,
                **route_extra,
            ),
        )
        text = "" if cancelled else strip_lenticular_artifacts(raw_text).strip()
        recitation_rescued = False
        if not cancelled and kept_terms and _is_dashscope_hotword_recitation(text, kept_terms):
            if eff_cancelled is not None and eff_cancelled():
                cancelled = True
                text = ""
            else:
                if (eff_deadline - self.clock_fn()) < _DASH_RECITATION_MIN_RESCUE_BUDGET_SEC:
                    raise self._fail(
                        "DashScope hotword recitation detected; insufficient timeout budget for rescue",
                        extra_secrets=(cred.value,),
                        retry_kind="transient",
                        retries_used=retries_used,
                        retry_reasons=retry_reasons,
                    )
                rescue_raw, rescue_retries, rescue_cancelled = self._execute_with_retry(
                    deadline=eff_deadline,
                    pacer_key=pacer_key,
                    is_cancelled=eff_cancelled,
                    cancel_token=cancel_token,
                    prior_retries_used=retries_used,
                    retry_reasons_out=retry_reasons,
                    attempt_fn=lambda rem: route_fn(
                        url,
                        headers,
                        model,
                        data_uri,
                        "",
                        cred.value,
                        timeout_sec=rem,
                        deadline=eff_deadline,
                        pacer_key=pacer_key,
                        is_cancelled=eff_cancelled,
                        cancel_token=cancel_token,
                        **route_extra,
                    ),
                )
                retries_used += rescue_retries
                if rescue_cancelled:
                    cancelled = True
                    text = ""
                else:
                    # Deliberate: accept empty-context rescue unconditionally so legitimate list dictation is never dropped.
                    text = strip_lenticular_artifacts(rescue_raw).strip()
                    recitation_rescued = True
        latency_ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
        return AsrResult(
            text=text,
            provider=self.provider_name,
            model=model,
            latency_ms=latency_ms,
            is_single_hop_refined=False,
            retries=retries_used,
            recitation_rescued=recitation_rescued,
            retry_reasons=tuple(retry_reasons),
        )

    def _call_compat_route(
        self,
        url: str,
        headers: Mapping[str, str],
        model: str,
        data_uri: str,
        ctx_text: str,
        secret: str,
        *,
        timeout_sec: float | None = None,
        deadline: float | None = None,
        pacer_key: str = "",
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> str:
        messages: list[dict[str, Any]] = []
        if ctx_text:
            messages.append(
                {
                    "role": "system",
                    "content": [{"type": "text", "text": ctx_text}],
                }
            )
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": data_uri},
                    }
                ],
            }
        )
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "asr_options": {"enable_itn": True},
        }
        resp = self._send(
            HttpRequest(
                url=url,
                method="POST",
                headers=headers,
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout_sec=self.cfg.asr.timeout_sec if timeout_sec is None else timeout_sec,
                cancel_token=cancel_token,
            ),
            extra_secrets=(secret,),
            deadline=deadline,
            pacer_key=pacer_key,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
        )
        try:
            data = resp.json()
        except ValueError:
            raw_txt = resp.text().strip()
            cat = classify_http_error_category(resp.status, non_json=True, error_message=raw_txt)
            raise self._fail_http(
                format_http_error_summary(resp.status, cat, prefix="DashScope compatible-mode"),
                resp,
                extra_secrets=(secret,),
                non_json=True,
                api_msg=raw_txt,
            ) from None

        if resp.status == 200:
            choice_block = extract_chat_choice_policy_block(data)
            if choice_block == "refusal":
                raise self._fail(
                    f"{self.provider_name} chat/completions blocked by refusal",
                    extra_secrets=(secret,),
                    retry_kind="never",
                )
            if choice_block:
                raise self._fail(
                    f"{self.provider_name} chat/completions blocked ({choice_block})",
                    extra_secrets=(secret,),
                    retry_kind="never",
                )

        compat_err = extract_openai_compat_error(data)
        if resp.status != 200 or compat_err is not None:
            err_code, err_type, err_msg = extract_http_error_fields("", data)
            if not err_msg and compat_err is not None:
                err_msg = compat_err[1]
            if err_code == "ASR_RESPONSE_HAVE_NO_WORDS" or "ASR_RESPONSE_HAVE_NO_WORDS" in err_msg:
                return ""
            cat = classify_http_error_category(
                resp.status,
                error_code=err_code,
                error_type=err_type,
                error_message=err_msg,
            )
            raise self._fail_http(
                format_http_error_summary(resp.status, cat, prefix="DashScope compatible-mode"),
                resp,
                data,
                extra_secrets=(secret,),
                api_code=err_code,
                api_msg=err_msg,
            )

        return extract_chat_message_text(data)

    def _call_native_route(
        self,
        url: str,
        headers: Mapping[str, str],
        model: str,
        data_uri: str,
        ctx_text: str,
        secret: str,
        *,
        audio_fmt: str = "wav",
        timeout_sec: float | None = None,
        deadline: float | None = None,
        pacer_key: str = "",
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> str:
        messages: list[dict[str, Any]] = []
        if ctx_text:
            messages.append({"role": "system", "content": [{"text": ctx_text}]})
        messages.append({"role": "user", "content": [{"audio": data_uri}]})
        payload = {
            "model": model,
            "input": {"messages": messages},
            "parameters": {
                "format": audio_fmt,
                "sample_rate": 16000,
                "asr_options": {"enable_itn": True},
            },
        }
        resp = self._send(
            HttpRequest(
                url=url,
                method="POST",
                headers=headers,
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout_sec=self.cfg.asr.timeout_sec if timeout_sec is None else timeout_sec,
                cancel_token=cancel_token,
            ),
            extra_secrets=(secret,),
            deadline=deadline,
            pacer_key=pacer_key,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
        )
        try:
            data = resp.json()
        except ValueError:
            raw_txt = resp.text().strip()
            cat = classify_http_error_category(resp.status, non_json=True, error_message=raw_txt)
            raise self._fail_http(
                format_http_error_summary(resp.status, cat, prefix="DashScope multimodal-generation"),
                resp,
                extra_secrets=(secret,),
                non_json=True,
                api_msg=raw_txt,
            ) from None

        code = str(data.get("code") or "")
        message = str(data.get("message") or "")
        if "ASR_RESPONSE_HAVE_NO_WORDS" in message or code == "ASR_RESPONSE_HAVE_NO_WORDS":
            return ""

        if resp.status != 200 or (code and not data.get("output")):
            err_code, err_type, err_msg = extract_http_error_fields("", data)
            cat = classify_http_error_category(
                resp.status,
                error_code=err_code or code,
                error_type=err_type,
                error_message=err_msg or message,
            )
            raise self._fail_http(
                format_http_error_summary(resp.status, cat, prefix="DashScope multimodal-generation"),
                resp,
                data,
                extra_secrets=(secret,),
                api_code=err_code or code,
                api_msg=err_msg or message,
            )

        output = data.get("output")
        if not isinstance(output, dict):
            return ""
        out_fin = str(output.get("finish_reason") or "").strip().lower()
        native_block = (
            out_fin
            if out_fin in ("content_filter", "safety")
            else extract_chat_choice_policy_block(output)
        )
        if native_block == "refusal":
            raise self._fail(
                f"{self.provider_name} multimodal-generation blocked by refusal",
                extra_secrets=(secret,),
                retry_kind="never",
            )
        if native_block:
            raise self._fail(
                f"{self.provider_name} multimodal-generation blocked ({native_block})",
                extra_secrets=(secret,),
                retry_kind="never",
            )
        if isinstance(output.get("text"), str):
            return output["text"].strip()
        return extract_chat_message_text(output)



# ---------------------------------------------------------------------------
# 3. Google Gemini Single-Hop Audio Provider (gemini)
# ---------------------------------------------------------------------------

SINGLE_HOP_AUDIO_TASK_REMINDER = SINGLE_HOP_TASK_REMINDER
GEMINI_AUDIO_SYSTEM_PROMPT = SINGLE_HOP_SYSTEM_PROMPT


def _resolve_single_hop_system_prompt(
    mode: str,
    extra_instructions: Sequence[str] = (),
) -> str:
    base = (
        SINGLE_HOP_GENERAL_SYSTEM_PROMPT
        if (mode or "agent").strip().lower() == "general"
        else SINGLE_HOP_SYSTEM_PROMPT
    )
    return append_extra_instructions(base, extra_instructions)


def _prepare_single_hop_context(
    ctx: AsrContext,
    manual_entries: Sequence[HotwordEntry],
    *,
    unprep_max_chars: int = 16000,
    strip_general_non_vocab: bool = False,
    keep_empty_session_tag: bool = False,
) -> tuple[list[str], str, int, int, bool, str, str, bool]:
    """Assemble prepared/unprepared single-hop context blocks.

    Returns ``(blocks, tail, ctx_chunks, ctx_chars, sent_vocab_hints, tail_vocab, skills_line, is_prepared)``.
    """
    is_general = (ctx.mode or "agent").strip().lower() == "general"
    if ctx.single_hop_prepared or ctx.context_blocks or ctx.git_block:
        blocks = (
            [b for b in ctx.context_blocks if _is_vocab_hints_block(b)]
            if (strip_general_non_vocab and is_general)
            else list(ctx.context_blocks)
        )
        if not any(_is_vocab_hints_block(b) for b in blocks):
            vocab_source: Sequence[HotwordEntry | str] = manual_entries or ctx.personal_hotwords
            if vocab_blk := format_stage2_vocabulary_hints(vocab_source):
                blocks = [vocab_blk, *blocks]
        sess_blocks = [b for b in blocks if not _is_vocab_hints_block(b)]
        tail_vocab = _format_single_hop_tail_vocabulary(ctx, blocks, manual_entries=manual_entries)
        sent_vocab = any(_is_vocab_hints_block(b) for b in blocks)
        if strip_general_non_vocab and is_general:
            return blocks, "", len(sess_blocks), sum(len(b) for b in sess_blocks), sent_vocab, tail_vocab, "", True
        skills = _extract_skills_reference_line(ctx.git_block)
        tail = "\n\n".join(filter(None, [ctx.git_block, tail_vocab]))
        return blocks, tail, len(sess_blocks), sum(len(b) for b in sess_blocks), sent_vocab, tail_vocab, skills, True

    vocab_blk, ctx_body, tail_vocab = _compose_single_hop_unprepared_parts(
        ctx, max_chars=unprep_max_chars, manual_entries=manual_entries
    )
    if strip_general_non_vocab:
        if is_general:
            return ([vocab_blk] if vocab_blk else []), "", 0, 0, bool(vocab_blk), tail_vocab, "", False
        blocks = [
            *([vocab_blk] if vocab_blk else []),
            *([f"<session_context>\n{ctx_body}\n</session_context>"] if ctx_body else []),
        ]
        return blocks, tail_vocab, 0, 0, bool(vocab_blk), tail_vocab, _extract_skills_reference_line(ctx_body), False

    skills = _extract_skills_reference_line(ctx_body)
    if vocab_blk:
        blocks = [
            vocab_blk,
            *([f"<session_context>\n{ctx_body}\n</session_context>"] if ctx_body else []),
            *([tail_vocab] if tail_vocab else []),
        ]
    else:
        unprep_body = "\n\n".join(filter(None, [ctx_body, tail_vocab]))
        if unprep_body:
            blocks = [f"<session_context>\n{unprep_body}\n</session_context>"]
        elif keep_empty_session_tag:
            blocks = ["<session_context>\n</session_context>"]
        else:
            blocks = []
    return blocks, "", 0, 0, bool(vocab_blk), tail_vocab, skills, False


class GeminiAudioProvider(BaseAsrProvider):
    provider_name = "gemini"
    single_hop = True

    def _require_key(self) -> CredentialItem:
        return self._resolve_custom_or_vendor_key(
            self.creds.gemini,
            "missing Gemini API key (set GEMINI_API_KEY or API_KEY_GEMINI)",
        )

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | Mapping[str, Any] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> AsrResult:
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        model = self.cfg.asr.effective_model("gemini")
        validate_effort_value(self.cfg.asr.effort, "asr.effort", allow_empty=True)
        gen_cfg = build_gemini_generation_config(
            model, self.cfg.asr.effective_effort("gemini"), temperature=0.1
        )
        if not wav_bytes:
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=model,
                latency_ms=0,
                is_single_hop_refined=True,
            )

        cred = self._require_key()
        base = (self.cfg.asr.base_url.strip() or GEMINI_DEFAULT_BASE_URL).rstrip("/")
        model_path = model if model.startswith("models/") else f"models/{model}"
        url = f"{base}/{model_path}:generateContent"

        t0 = self.clock_fn()
        personal_table = _resolve_single_hop_snapshot(context, env=self.env)
        ctx = _coerce_context(context, env=self.env, personal_table=personal_table)
        manual_entries = order_stage2_entries(personal_table.entries) if personal_table is not None else []
        eff_timeout = effective_single_hop_timeout_sec(self.cfg.asr.timeout_sec, wav_bytes)
        audio_bytes, audio_fmt = _prepare_single_hop_audio(
            wav_bytes,
            timeout_sec=min(15.0, eff_timeout),
            env=self.env,
            is_cancelled=eff_cancelled,
            cancel_token=cancel_token,
        )
        if eff_cancelled is not None and eff_cancelled():
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=model,
                latency_ms=max(0, int(round((self.clock_fn() - t0) * 1000))),
                is_single_hop_refined=True,
            )
        b64_audio = base64.b64encode(audio_bytes).decode("ascii")
        mime_type = f"audio/{audio_fmt}"

        blocks, tail, ctx_chunks, ctx_chars, sent_vocab_hints, sent_tail_vocab_txt, sent_skills_txt, _ = (
            _prepare_single_hop_context(ctx, manual_entries)
        )
        parts: list[dict[str, Any]] = [{"text": blk} for blk in blocks]
        if tail:
            parts.append({"text": tail})
        parts.append(
            {
                "inlineData": {
                    "mimeType": mime_type,
                    "data": b64_audio,
                }
            }
        )
        parts.append({"text": SINGLE_HOP_AUDIO_TASK_REMINDER})
        payload = {
            "systemInstruction": {
                "parts": [
                    {
                        "text": _resolve_single_hop_system_prompt(
                            ctx.mode, self.cfg.refiner.extra_instructions
                        )
                    }
                ]
            },
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_cfg,
        }
        headers = {
            "x-goog-api-key": cred.value,
            "Content-Type": "application/json",
        }
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        pacer_key = make_rate_pacer_key(self.provider_name, url, cred.value)

        deadline = self.clock_fn() + eff_timeout
        usage_box: list[_TokenUsageTuple] = [_EMPTY_USAGE]
        audio_tok_box: list[int | None] = [None]

        def _attempt(rem: float) -> str:
            resp = self._send(
                HttpRequest(
                    url=url,
                    method="POST",
                    headers=headers,
                    body=body_bytes,
                    timeout_sec=rem,
                    cancel_token=cancel_token,
                ),
                extra_secrets=(cred.value,),
                deadline=deadline,
                pacer_key=pacer_key,
                is_cancelled=eff_cancelled,
                cancel_token=cancel_token,
            )
            try:
                data = resp.json()
            except ValueError:
                raw_txt = resp.text().strip()
                cat = classify_http_error_category(resp.status, non_json=True, error_message=raw_txt)
                raise self._fail_http(
                    format_http_error_summary(resp.status, cat, prefix="Gemini generateContent"),
                    resp,
                    extra_secrets=(cred.value,),
                    non_json=True,
                    api_msg=raw_txt,
                ) from None

            if resp.status != 200 or (data.get("error") and not data.get("candidates")):
                err_code, err_type, err_msg = extract_http_error_fields("", data)
                cat = classify_http_error_category(
                    resp.status,
                    error_code=err_code,
                    error_type=err_type,
                    error_message=err_msg,
                )
                raise self._fail_http(
                    format_http_error_summary(resp.status, cat, prefix="Gemini generateContent"),
                    resp,
                    data,
                    extra_secrets=(cred.value,),
                    api_code=err_code,
                    api_msg=err_msg,
                )

            usage_box[0] = _extract_gemini_usage(data)
            audio_tok_box[0] = _extract_gemini_audio_tokens(data)
            if isinstance(pf := data.get("promptFeedback"), Mapping) and pf.get("blockReason"):
                block_reason = sanitize_gemini_block_reason(pf.get("blockReason"))
                raise self._fail(
                    f"Gemini generateContent blocked ({block_reason})",
                    extra_secrets=(cred.value,),
                    retry_kind="never",
                )
            candidates = data.get("candidates")
            if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
                return ""

            finish_reason = str(candidates[0].get("finishReason") or "").strip().upper()
            if finish_reason in _GEMINI_BLOCKED_FINISH_REASONS:
                raise self._fail(
                    f"Gemini generateContent blocked ({finish_reason})",
                    extra_secrets=(cred.value,),
                    retry_kind="never",
                )
            if finish_reason == "MAX_TOKENS":
                raise self._fail(
                    f"Gemini generateContent truncated ({finish_reason})",
                    extra_secrets=(cred.value,),
                    retry_kind="never",
                )

            cand_content = candidates[0].get("content")
            resp_parts = cand_content.get("parts") if isinstance(cand_content, dict) else None
            if not isinstance(resp_parts, list):
                resp_parts = []
            out_chunks: list[str] = []
            for p in resp_parts:
                if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str):
                    out_chunks.append(p["text"])
            return "".join(out_chunks)

        retry_reasons: list[str] = []
        raw_out, retries_used, cancelled = self._execute_with_retry(
            deadline=deadline,
            pacer_key=pacer_key,
            is_cancelled=eff_cancelled,
            attempt_fn=_attempt,
            budget_sec=eff_timeout,
            cancel_token=cancel_token,
            retry_reasons_out=retry_reasons,
        )
        latency_ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
        in_tok, cached_tok, out_tok, rsn_tok = usage_box[0] if not cancelled else _EMPTY_USAGE
        return AsrResult(
            text=(
                ""
                if cancelled
                else _normalize_single_hop_text(
                    raw_out,
                    strip_vocab_echo=sent_vocab_hints,
                    sent_tail_vocab=sent_tail_vocab_txt,
                    sent_skills_line=sent_skills_txt,
                )
            ),
            provider=self.provider_name,
            model=model,
            latency_ms=latency_ms,
            is_single_hop_refined=True,
            retries=retries_used,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            reasoning_tokens=rsn_tok,
            context_chars=ctx_chars,
            context_chunks=ctx_chunks,
            audio_tokens=audio_tok_box[0] if not cancelled else None,
            retry_reasons=tuple(retry_reasons),
        )


# ---------------------------------------------------------------------------
# 4. Dedicated STT Audio Transcriptions (/audio/transcriptions)
# ---------------------------------------------------------------------------


def _encode_multipart_formdata(
    fields: Sequence[tuple[str, str]],
    file_field: tuple[str, str, str, bytes],
) -> tuple[str, bytes]:
    boundary = f"----VoiceInputBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    bnd_line = f"--{boundary}\r\n".encode("ascii")

    for name, val in fields:
        chunks.append(bnd_line)
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        )
        chunks.append(val.encode("utf-8"))
        chunks.append(b"\r\n")

    fname_field, filename, content_type, file_bytes = file_field
    chunks.append(bnd_line)
    chunks.append(
        (
            f'Content-Disposition: form-data; name="{fname_field}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


class _BearerProviderMixin(BaseAsrProvider):
    """Shared base_url + strict per-provider Bearer key resolver."""

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials,
        *,
        provider_name: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(cfg, creds, **kwargs)
        if provider_name:
            self.provider_name = provider_name.strip().lower()

    def _resolve_base_url(self) -> str:
        base = self.cfg.asr.effective_base_url(self.provider_name).strip().rstrip("/")
        if not base:
            if self.provider_name == "openai-compatible":
                raise ConfigError(
                    "asr.base_url must be explicitly set when asr.provider is 'openai-compatible' "
                    "(use asr.provider='openai' for the official OpenAI API)"
                )
            base = OPENAI_DEFAULT_BASE_URL
        return base

    def _resolve_bearer_key(self, url: str) -> str | None:
        explicit_env = self.cfg.asr.api_key_env.strip()
        if explicit_env:
            if self.creds.asr_custom is None or not self.creds.asr_custom.value:
                raise self._fail(
                    f"configured asr.api_key_env {explicit_env!r} is not set or empty"
                )
            return self.creds.asr_custom.value
        vendor_item = self.creds.for_provider(self.provider_name)
        if vendor_item is not None and vendor_item.value:
            return vendor_item.value
        if self.provider_name == "openai-compatible" and _is_loopback_url(url):
            return None
        raise self._fail(_missing_key_hint(self.provider_name, stage="asr"))


def _is_openai_gpt_transcribe_model(provider_name: str, model: str) -> bool:
    """Return True for official OpenAI ``gpt-transcribe*`` models that support native ``keywords[]``."""
    if (provider_name or "").strip().lower() != "openai":
        return False
    slug = (model or "").strip().lower().split("/", 1)[-1].split(":", 1)[0]
    return slug == "gpt-transcribe" or slug.startswith("gpt-transcribe-")


def _is_official_openai_audio_endpoint(provider_name: str, base: str) -> bool:
    if (provider_name or "").strip().lower() != "openai":
        return False
    b = (base or "").strip(" ")
    if b.endswith("/"):
        b = b[:-1]
    if b.endswith("/audio/transcriptions"):
        b = b[: -len("/audio/transcriptions")]
    return not b.endswith("/") and is_openai_official_url(b, allow_empty=False) and not b.endswith("/responses")


OPENROUTER_ASR_MAX_CHUNK_SEC = 300.0


class AudioTranscriptionsAsrProvider(_BearerProviderMixin):
    provider_name = "openai-compatible"

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials,
        *,
        provider_name: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(cfg, creds, provider_name=provider_name, **kwargs)
        if self.provider_name == "openrouter" and self.max_chunk_sec is None:
            self.max_chunk_sec = OPENROUTER_ASR_MAX_CHUNK_SEC

    supports_deadline = True

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | Mapping[str, Any] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
    ) -> AsrResult:
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        model = self.cfg.asr.effective_model(self.provider_name)
        base = self._resolve_base_url()
        if not wav_bytes:
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=model,
                latency_ms=0,
                is_single_hop_refined=False,
            )

        url = base if base.endswith("/audio/transcriptions") else f"{base}/audio/transcriptions"
        if deadline is not None and self.clock_fn() >= deadline:
            raise self._fail(
                f"{self.provider_name} audio/transcriptions timed out before request preparation",
                retry_kind="never",
                retry_reason="budget_timeout",
                request_sent=False,
            )
        api_key = self._resolve_bearer_key(url)
        secrets: tuple[str, ...] = (api_key,) if api_key else ()
        pacer_key = make_rate_pacer_key(self.provider_name, url, api_key or "")
        ctx = _coerce_context(context, env=self.env)

        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        t0 = self.clock_fn()
        eff_timeout = float(self.cfg.asr.timeout_sec)
        if self.provider_name == "openrouter":
            # OpenRouter /api/v1/audio/transcriptions accepts JSON input_audio (raw Base64 mp3/wav),
            # ignores Whisper 'prompt', and supports 'keyterms' on verified upstream STT models.
            # Pre-compress to 32 kbps mono MP3 when ffmpeg is available; gracefully fall back to WAV.
            audio_bytes, audio_fmt, pre_cancelled = self._precompress_stt_audio(
                wav_bytes,
                min_wav_bytes=0,
                stage="audio/transcriptions",
                eff_timeout=eff_timeout,
                deadline=deadline,
                extra_secrets=secrets,
                is_cancelled=eff_cancelled,
                cancel_token=cancel_token,
                prepare_fn=_prepare_openrouter_stt_audio,
            )
            if pre_cancelled:
                return AsrResult(
                    text="",
                    provider=self.provider_name,
                    model=model,
                    latency_ms=max(0, int(round((self.clock_fn() - t0) * 1000))),
                    is_single_hop_refined=False,
                )
            b64_audio = base64.b64encode(audio_bytes).decode("ascii")
            json_payload: dict[str, Any] = {
                "model": model,
                "input_audio": {"data": b64_audio, "format": audio_fmt},
                "response_format": "json",
            }
            if _has_any_hotwords(ctx):
                kt_budget = project_stage1_hotwords(
                    ctx, "openrouter", model=model, api="audio-transcriptions"
                )
                if kt_budget.kept:
                    json_payload["keyterms"] = list(kt_budget.kept)
            headers["Content-Type"] = "application/json"
            body = json.dumps(json_payload, ensure_ascii=False).encode("utf-8")
        else:
            upload_bytes, upload_fmt = wav_bytes, "wav"
            if _is_official_openai_audio_endpoint(self.provider_name, base):
                upload_bytes, upload_fmt, pre_cancelled = self._precompress_stt_audio(
                    wav_bytes,
                    min_wav_bytes=OPENAI_STT_MP3_MIN_WAV_BYTES,
                    stage="audio/transcriptions",
                    eff_timeout=eff_timeout,
                    deadline=deadline,
                    extra_secrets=secrets,
                    is_cancelled=eff_cancelled,
                    cancel_token=cancel_token,
                )
                if pre_cancelled:
                    return AsrResult(
                        text="",
                        provider=self.provider_name,
                        model=model,
                        latency_ms=max(0, int(round((self.clock_fn() - t0) * 1000))),
                        is_single_hop_refined=False,
                    )
            file_field = (
                ("file", "audio.mp3", "audio/mpeg", upload_bytes)
                if upload_fmt == "mp3"
                else ("file", "audio.wav", "audio/wav", upload_bytes)
            )
            if _is_openai_gpt_transcribe_model(self.provider_name, model):
                # Native OpenAI gpt-transcribe accepts repeated multipart keywords[] (<=50 sanitized terms)
                # separately from concise dialog/git prompt context.
                fields: list[tuple[str, str]] = [
                    ("model", model),
                    ("response_format", "json"),
                ]
                if _has_any_hotwords(ctx):
                    kw_budget = project_stage1_hotwords(
                        ctx, "openai", model=model, api="audio-transcriptions"
                    )
                    for kw in kw_budget.kept:
                        fields.append(("keywords[]", kw))
                prompt = _compose_stt_prompt_text(ctx, max_chars=2000, include_hotwords=False)
                if prompt:
                    fields.append(("prompt", prompt))
            else:
                prompt = _compose_stt_prompt_text(ctx, max_chars=2000)
                fields = [
                    ("model", model),
                    ("response_format", "json"),
                ]
                if prompt:
                    fields.append(("prompt", prompt))
            content_type, body = _encode_multipart_formdata(fields, file_field)
            headers["Content-Type"] = content_type

        _, eff_deadline = self._resolve_deadline(
            eff_timeout, deadline, stage="audio/transcriptions", extra_secrets=secrets
        )

        def _attempt(rem: float) -> str:
            resp = self._send(
                HttpRequest(
                    url=url,
                    method="POST",
                    headers=headers,
                    body=body,
                    timeout_sec=rem,
                    cancel_token=cancel_token,
                ),
                extra_secrets=secrets,
                deadline=eff_deadline,
                pacer_key=pacer_key,
                is_cancelled=eff_cancelled,
                cancel_token=cancel_token,
            )

            if resp.status != 200:
                try:
                    err_data = resp.json()
                    non_json = False
                except ValueError:
                    err_data = {}
                    non_json = True
                raw_txt = resp.text().strip() if non_json else ""
                err_code, err_type, err_msg = extract_http_error_fields(raw_txt, err_data)
                cat = classify_http_error_category(
                    resp.status,
                    non_json=non_json,
                    error_code=err_code,
                    error_type=err_type,
                    error_message=err_msg,
                )
                raise self._fail_http(
                    format_http_error_summary(
                        resp.status, cat, prefix=f"{self.provider_name} audio/transcriptions"
                    ),
                    resp,
                    err_data,
                    extra_secrets=secrets,
                    non_json=non_json,
                    api_code=err_code,
                    api_msg=err_msg,
                )

            try:
                data = resp.json()
            except ValueError:
                raw_txt = resp.text().strip()
                cat = classify_http_error_category(resp.status, non_json=True, error_message=raw_txt)
                raise self._fail_http(
                    format_http_error_summary(
                        resp.status, cat, prefix=f"{self.provider_name} audio/transcriptions"
                    ),
                    resp,
                    extra_secrets=secrets,
                    non_json=True,
                    api_msg=raw_txt,
                ) from None

            if data.get("error"):
                err_code, err_type, err_msg = extract_http_error_fields("", data)
                cat = classify_http_error_category(
                    resp.status,
                    error_code=err_code,
                    error_type=err_type,
                    error_message=err_msg,
                )
                raise self._fail_http(
                    format_http_error_summary(
                        resp.status, cat, prefix=f"{self.provider_name} audio/transcriptions"
                    ),
                    resp,
                    data,
                    extra_secrets=secrets,
                    api_code=err_code,
                    api_msg=err_msg,
                )

            raw_text = data.get("text")
            return str(raw_text) if isinstance(raw_text, str) else ""

        retry_reasons: list[str] = []
        raw_out, retries_used, cancelled = self._execute_with_retry(
            deadline=eff_deadline,
            pacer_key=pacer_key,
            is_cancelled=eff_cancelled,
            attempt_fn=_attempt,
            cancel_token=cancel_token,
            retry_reasons_out=retry_reasons,
        )
        latency_ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
        text = "" if cancelled else strip_lenticular_artifacts(raw_out).strip()

        return AsrResult(
            text=text,
            provider=self.provider_name,
            model=model,
            latency_ms=latency_ms,
            is_single_hop_refined=False,
            retries=retries_used,
            retry_reasons=tuple(retry_reasons),
        )


class OpenRouterASRProvider(AudioTranscriptionsAsrProvider):
    """Dedicated OpenRouter STT provider (300s chunk ceiling: 3.1 MB MP3 / 12.8 MB WAV fallback < 25 MB)."""

    provider_name = "openrouter"
    max_chunk_sec = OPENROUTER_ASR_MAX_CHUNK_SEC


OpenAICompatAsrProvider = AudioTranscriptionsAsrProvider


# ---------------------------------------------------------------------------
# 4b. DeepSeek Dedicated STT Provider (/v1/tools/asr)
# ---------------------------------------------------------------------------

DEEPSEEK_ASR_MAX_WAV_BYTES = 8 * 1024 * 1024
DEEPSEEK_ASR_MAX_DURATION_SEC = 120.0
DEEPSEEK_ASR_MAX_CHUNK_SEC = 115.0
_DEEPSEEK_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")


def _resolve_deepseek_asr_url(base_url: str) -> str:
    return resolve_deepseek_endpoint_url(base_url, "/tools/asr")


def _try_read_wav_duration_sec(wav_bytes: bytes) -> float | None:
    """Safely parse RIFF/WAVE header duration; return None for non-WAV or malformed inputs."""
    if len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
        return None
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            rate = wf.getframerate()
            nframes = wf.getnframes()
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            if rate <= 0 or nframes < 0 or nch <= 0 or sw <= 0 or nframes * nch * sw > len(wav_bytes):
                return None
            return float(nframes) / float(rate)
    except (wave.Error, EOFError, OSError):
        return None


class DeepSeekAsrProvider(_BearerProviderMixin):
    provider_name = "deepseek"
    single_hop = False
    supports_deadline = True
    max_chunk_sec = DEEPSEEK_ASR_MAX_CHUNK_SEC

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | Mapping[str, Any] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
    ) -> AsrResult:
        del context  # DeepSeek /tools/asr only accepts the 'file' audio field (no prompt/hotwords/model).
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        model = self.cfg.asr.effective_model("deepseek")
        if not wav_bytes:
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=model,
                latency_ms=0,
                is_single_hop_refined=False,
            )
        if deadline is not None and self.clock_fn() >= deadline:
            raise self._fail(
                "deepseek tools/asr timed out before request preparation",
                retry_kind="never",
                retry_reason="budget_timeout",
                request_sent=False,
            )
        if len(wav_bytes) > DEEPSEEK_ASR_MAX_WAV_BYTES:
            size_mib = len(wav_bytes) / (1024 * 1024)
            raise self._fail(
                f"DeepSeek ASR audio payload exceeds 8 MiB limit ({size_mib:.2f} MiB > 8.00 MiB)",
                retry_kind="never",
            )
        wav_dur_sec = _try_read_wav_duration_sec(wav_bytes)
        if wav_dur_sec is not None and wav_dur_sec > DEEPSEEK_ASR_MAX_DURATION_SEC:
            raise self._fail(
                f"DeepSeek ASR audio duration exceeds 120s limit ({wav_dur_sec:.1f}s > 120.0s)",
                retry_kind="never",
            )

        try:
            url = _resolve_deepseek_asr_url(self.cfg.asr.effective_base_url("deepseek"))
        except ValueError as exc:
            raise self._fail(
                f"invalid DeepSeek ASR base_url: {exc}",
                extra_secrets=self.creds.all_secret_values(),
                retry_kind="never",
            ) from None
        api_key = self._resolve_bearer_key(url)
        assert api_key  # built-in deepseek always requires an API key
        secrets: tuple[str, ...] = (api_key,)
        pacer_key = make_rate_pacer_key(self.provider_name, url, api_key)

        content_type, body = _encode_multipart_formdata(
            (),
            ("file", "audio.wav", "audio/wav", wav_bytes),
        )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": content_type,
        }

        eff_timeout = float(self.cfg.asr.timeout_sec)
        t0, eff_deadline = self._resolve_deadline(
            eff_timeout, deadline, stage="tools/asr", extra_secrets=secrets
        )
        meta_box: list[tuple[str, int | None]] = [("", None)]

        def _attempt(rem: float) -> str:
            resp = self._send(
                HttpRequest(
                    url=url,
                    method="POST",
                    headers=headers,
                    body=body,
                    timeout_sec=rem,
                    cancel_token=cancel_token,
                ),
                extra_secrets=secrets,
                deadline=eff_deadline,
                pacer_key=pacer_key,
                is_cancelled=eff_cancelled,
                cancel_token=cancel_token,
            )

            if resp.status != 200:
                try:
                    err_data = resp.json()
                    non_json = False
                except ValueError:
                    err_data = {}
                    non_json = True
                raw_txt = resp.text().strip() if non_json else ""
                compat_err = extract_openai_compat_error(err_data) if err_data else None
                err_code, err_type, raw_err_msg = extract_http_error_fields(raw_txt, err_data)
                if not raw_err_msg and compat_err is not None:
                    raw_err_msg = compat_err[1]
                cat = classify_http_error_category(
                    resp.status,
                    non_json=non_json,
                    error_code=err_code,
                    error_type=err_type,
                    error_message=raw_err_msg,
                )
                raise self._fail_http(
                    format_http_error_summary(resp.status, cat, prefix="deepseek tools/asr"),
                    resp,
                    err_data,
                    extra_secrets=secrets,
                    non_json=non_json,
                    api_code=err_code,
                    api_msg=raw_err_msg,
                )

            try:
                raw_json = json.loads(resp.text())
            except ValueError:
                raise self._fail_http(
                    f"deepseek tools/asr returned non-JSON response (HTTP {resp.status}, {len(resp.body)} bytes)",
                    resp,
                    extra_secrets=secrets,
                    non_json=True,
                ) from None

            if not isinstance(raw_json, dict):
                raise self._fail(
                    f"deepseek tools/asr returned non-object JSON (HTTP {resp.status}, got {type(raw_json).__name__})",
                    extra_secrets=secrets,
                    retry_kind="never",
                )
            data: dict[str, Any] = raw_json

            if data.get("error"):
                err_code, err_type, raw_msg = extract_http_error_fields("", data)
                cat = classify_http_error_category(
                    resp.status,
                    error_code=err_code,
                    error_type=err_type,
                    error_message=raw_msg,
                )
                raise self._fail_http(
                    format_http_error_summary(resp.status, cat, prefix="deepseek tools/asr"),
                    resp,
                    data,
                    extra_secrets=secrets,
                    api_code=err_code,
                    api_msg=raw_msg,
                )

            if "text" not in data or not isinstance(data["text"], str):
                raw_type = type(data.get("text")).__name__ if "text" in data else "missing"
                raise self._fail(
                    f"deepseek tools/asr returned invalid response ('text' is {raw_type}, expected str)",
                    extra_secrets=secrets,
                    retry_kind="never",
                )
            raw_text = data["text"]
            raw_req_id = data.get("request_id")
            stripped_req_id = raw_req_id.strip() if isinstance(raw_req_id, str) else ""
            req_id = (
                self._safe_excerpt(stripped_req_id, secrets, limit=128)
                if stripped_req_id and _DEEPSEEK_REQUEST_ID_RE.fullmatch(stripped_req_id)
                else ""
            )
            dur_ms = _opt_int(data.get("duration_ms"))
            if dur_ms is not None and dur_ms < 0:
                dur_ms = None
            meta_box[0] = (req_id, dur_ms)
            return raw_text

        retry_reasons: list[str] = []
        raw_out, retries_used, cancelled = self._execute_with_retry(
            deadline=eff_deadline,
            pacer_key=pacer_key,
            is_cancelled=eff_cancelled,
            attempt_fn=_attempt,
            cancel_token=cancel_token,
            retry_reasons_out=retry_reasons,
        )
        latency_ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
        text = "" if cancelled else strip_lenticular_artifacts(raw_out).strip()
        req_id, dur_ms = meta_box[0] if not cancelled else ("", None)
        return AsrResult(
            text=text,
            provider=self.provider_name,
            model=model,
            latency_ms=latency_ms,
            is_single_hop_refined=False,
            retries=retries_used,
            request_id=req_id,
            duration_ms=dur_ms,
            retry_reasons=tuple(retry_reasons),
        )


# ---------------------------------------------------------------------------
# 5. Multimodal Single-Hop Chat Audio Provider (/chat/completions)
# ---------------------------------------------------------------------------

CHAT_AUDIO_SYSTEM_PROMPT = SINGLE_HOP_SYSTEM_PROMPT
CHAT_AUDIO_TASK_REMINDER = SINGLE_HOP_TASK_REMINDER


class ChatAudioAsrProvider(_BearerProviderMixin):
    provider_name = "openrouter"
    single_hop = True

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | Mapping[str, Any] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> AsrResult:
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        model = self.cfg.asr.effective_model(self.provider_name)
        if self.provider_name == "dashscope":
            url = _resolve_dashscope_url(self.cfg.asr.base_url, use_native=False)
        else:
            base = self._resolve_base_url()
            url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        if not wav_bytes:
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=model,
                latency_ms=0,
                is_single_hop_refined=True,
            )

        api_key = self._resolve_bearer_key(url)
        secrets: tuple[str, ...] = (api_key,) if api_key else ()
        pacer_key = make_rate_pacer_key(self.provider_name, url, api_key or "")

        t0 = self.clock_fn()
        personal_table = _resolve_single_hop_snapshot(context, env=self.env)
        ctx = _coerce_context(context, env=self.env, personal_table=personal_table)
        manual_entries = order_stage2_entries(personal_table.entries) if personal_table is not None else []
        eff_timeout = effective_single_hop_timeout_sec(self.cfg.asr.timeout_sec, wav_bytes)
        audio_bytes, audio_fmt = _prepare_single_hop_audio(
            wav_bytes,
            timeout_sec=min(15.0, eff_timeout),
            env=self.env,
            is_cancelled=eff_cancelled,
            cancel_token=cancel_token,
        )
        if eff_cancelled is not None and eff_cancelled():
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=model,
                latency_ms=max(0, int(round((self.clock_fn() - t0) * 1000))),
                is_single_hop_refined=True,
            )
        b64_audio = base64.b64encode(audio_bytes).decode("ascii")
        audio_obj = (
            {"data": f"data:audio/{audio_fmt};base64,{b64_audio}", "format": audio_fmt}
            if self.provider_name == "dashscope"
            else {"data": b64_audio, "format": audio_fmt}
        )

        blocks, tail, ctx_chunks, ctx_chars, sent_vocab_hints, sent_tail_vocab_txt, sent_skills_txt, is_prepared = (
            _prepare_single_hop_context(ctx, manual_entries, keep_empty_session_tag=True)
        )
        bps = (
            set(openrouter_cache_breakpoints(self.provider_name, model, context_blocks=blocks))
            if is_prepared
            else set()
        )
        ctx_parts: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": blk,
                **({"cache_control": {"type": "ephemeral"}} if idx in bps else {}),
            }
            for idx, blk in enumerate(blocks)
        ]
        user_content: list[dict[str, Any]] = [
            *ctx_parts,
            *([{"type": "text", "text": tail}] if tail else []),
            {"type": "input_audio", "input_audio": audio_obj},
            {"type": "text", "text": CHAT_AUDIO_TASK_REMINDER},
        ]

        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": _resolve_single_hop_system_prompt(
                        ctx.mode, self.cfg.refiner.extra_instructions
                    ),
                },
                {"role": "user", "content": user_content},
            ],
            "stream": False,
        }
        if not _is_openai_reasoning_model(model):
            payload["temperature"] = 0.1
        if (
            self.provider_name in ("openrouter", "dashscope")
            or "audio" in model.lower()
            or "omni" in model.lower()
        ):
            payload["modalities"] = ["text"]
        validate_effort_value(self.cfg.asr.effort, "asr.effort", allow_empty=True)
        apply_chat_effort_params(
            payload,
            provider=self.provider_name,
            model=model,
            effort=self.cfg.asr.effective_effort(self.provider_name),
            base_url=url,
        )

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        deadline = self.clock_fn() + eff_timeout
        usage_box: list[_TokenUsageTuple] = [_EMPTY_USAGE]
        audio_tok_box: list[int | None] = [None]

        def _attempt(rem: float) -> str:
            resp = self._send(
                HttpRequest(
                    url=url,
                    method="POST",
                    headers=headers,
                    body=body_bytes,
                    timeout_sec=rem,
                    cancel_token=cancel_token,
                ),
                extra_secrets=secrets,
                deadline=deadline,
                pacer_key=pacer_key,
                is_cancelled=eff_cancelled,
                cancel_token=cancel_token,
            )
            try:
                data = resp.json()
            except ValueError:
                raw_txt = resp.text().strip()
                cat = classify_http_error_category(resp.status, non_json=True, error_message=raw_txt)
                raise self._fail_http(
                    format_http_error_summary(
                        resp.status, cat, prefix=f"{self.provider_name} chat/completions"
                    ),
                    resp,
                    extra_secrets=secrets,
                    non_json=True,
                    api_msg=raw_txt,
                ) from None

            if resp.status == 200:
                choice_block = extract_chat_choice_policy_block(data)
                if choice_block == "refusal":
                    raise self._fail(
                        f"{self.provider_name} chat/completions blocked by refusal",
                        extra_secrets=secrets,
                        retry_kind="never",
                    )
                if choice_block:
                    raise self._fail(
                        f"{self.provider_name} chat/completions blocked ({choice_block})",
                        extra_secrets=secrets,
                        retry_kind="never",
                    )

            compat_err = extract_openai_compat_error(data)
            if resp.status != 200 or compat_err is not None:
                err_code, err_type, err_msg = extract_http_error_fields("", data)
                if not err_msg and compat_err is not None:
                    err_msg = compat_err[1]
                cat = classify_http_error_category(
                    resp.status,
                    error_code=err_code,
                    error_type=err_type,
                    error_message=err_msg,
                )
                raise self._fail_http(
                    format_http_error_summary(
                        resp.status, cat, prefix=f"{self.provider_name} chat/completions"
                    ),
                    resp,
                    data,
                    extra_secrets=secrets,
                    api_code=err_code,
                    api_msg=err_msg,
                )

            choices = data.get("choices")
            c0 = (
                choices[0]
                if isinstance(choices, list) and choices and isinstance(choices[0], Mapping)
                else {}
            )
            fin = str(c0.get("finish_reason") or "").strip().lower()
            if fin == "length":
                raise self._fail(
                    f"{self.provider_name} chat/completions truncated ({fin})",
                    extra_secrets=secrets,
                    retry_kind="never",
                )

            usage_box[0] = _extract_token_usage(data, default_zero_details=False)
            audio_tok_box[0] = _extract_audio_tokens(data)
            return extract_chat_message_text(data)

        retry_reasons: list[str] = []
        raw_out, retries_used, cancelled = self._execute_with_retry(
            deadline=deadline,
            pacer_key=pacer_key,
            is_cancelled=eff_cancelled,
            attempt_fn=_attempt,
            budget_sec=eff_timeout,
            cancel_token=cancel_token,
            retry_reasons_out=retry_reasons,
        )
        latency_ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
        out_text = (
            ""
            if cancelled
            else _normalize_single_hop_text(
                raw_out,
                strip_vocab_echo=sent_vocab_hints,
                sent_tail_vocab=sent_tail_vocab_txt,
                sent_skills_line=sent_skills_txt,
            )
        )
        in_tok, cached_tok, out_tok, rsn_tok = usage_box[0] if not cancelled else _EMPTY_USAGE
        return AsrResult(
            text=out_text,
            provider=self.provider_name,
            model=model,
            latency_ms=latency_ms,
            is_single_hop_refined=True,
            retries=retries_used,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            reasoning_tokens=rsn_tok,
            context_chars=ctx_chars,
            context_chunks=ctx_chunks,
            audio_tokens=audio_tok_box[0] if not cancelled else None,
            retry_reasons=tuple(retry_reasons),
        )


# ---------------------------------------------------------------------------
# 6. Local CLI Native Audio Single-Hop Providers (codex-cli & agy)
# ---------------------------------------------------------------------------

# Safe chunk ceiling for uncompressed PCM WAV fallback when ffmpeg is absent
# (prevents oversized base64 WAV turns from triggering context compaction / payload issues).
CODEX_CLI_ASR_MAX_CHUNK_SEC: float = 180.0
CODEX_CLI_AUDIO_MP3_BITRATE_KBPS: int = 32
AGY_ASR_MAX_CHUNK_SEC: float = 180.0
AGY_AUDIO_MP3_BITRATE_KBPS: int = 32


@dataclass(frozen=True)
class _LocalCliSingleHopInputs:
    """Named bundle of shared context/personal-history inputs for local CLI single-hop audio providers."""

    ctx: AsrContext
    mode: str
    blocks: list[str]
    personal_log_blocks: list[str]
    dynamic_tail: str
    context_chunks: int
    context_chars: int
    input_has_prior: bool
    sent_vocab_hints: bool
    sent_tail_vocab_txt: str
    sent_skills_txt: str


def _prepare_local_cli_single_hop_inputs(
    cfg: Config,
    context: AsrContext | Mapping[str, Any] | None,
    *,
    env: Mapping[str, str],
) -> _LocalCliSingleHopInputs:
    """Prepare shared context/personal-history inputs for local CLI single-hop audio providers."""
    personal_table = _resolve_single_hop_snapshot(context, env=env)
    ctx = _coerce_context(context, env=env, personal_table=personal_table)
    manual_entries = order_stage2_entries(personal_table.entries) if personal_table is not None else []
    eff_mode = (ctx.mode or "agent").strip().lower() or "agent"

    personal_log_blocks: list[str] = []
    if (
        eff_mode == "general"
        and cfg.refiner.general_history.enabled
        and not ctx.origin_drifted
        and not ctx.isolate_session
    ):
        for chunk in ctx.general_history:
            raw_chunk = str(chunk or "").strip()
            if not raw_chunk:
                continue
            if raw_chunk.lstrip().startswith("<personal_dictation_log"):
                personal_log_blocks.append(raw_chunk)
            elif formatted := format_personal_dictation_chunk(raw_chunk):
                personal_log_blocks.append(formatted)

    unprep_cap = (
        min(16000, cfg.refiner.context_max_chars)
        if cfg.refiner.context_max_chars > 0
        else 0
    )
    (
        blocks,
        dynamic_tail,
        ctx_chunks,
        ctx_chars,
        sent_vocab_hints,
        sent_tail_vocab_txt,
        sent_skills_txt,
        is_prepared,
    ) = _prepare_single_hop_context(
        ctx, manual_entries, unprep_max_chars=unprep_cap, strip_general_non_vocab=True
    )
    input_has_prior = (
        is_prepared
        and eff_mode != "general"
        and any(b.startswith("<prior_session_reference") for b in blocks)
    )
    if eff_mode == "general" and personal_log_blocks:
        ctx_chunks, ctx_chars = len(personal_log_blocks), sum(len(b) for b in personal_log_blocks)
    return _LocalCliSingleHopInputs(
        ctx=ctx,
        mode=eff_mode,
        blocks=blocks,
        personal_log_blocks=personal_log_blocks,
        dynamic_tail=dynamic_tail,
        context_chunks=ctx_chunks,
        context_chars=ctx_chars,
        input_has_prior=input_has_prior,
        sent_vocab_hints=sent_vocab_hints,
        sent_tail_vocab_txt=sent_tail_vocab_txt,
        sent_skills_txt=sent_skills_txt,
    )


class CodexCliAudioProvider(BaseAsrProvider):
    """Thin single-hop ASR provider delegating native audio turns to ``CodexCliRefiner``."""

    provider_name = "codex-cli"
    single_hop = True
    supports_general_history = True
    reports_used_prior_session = True
    supports_deadline = True
    max_chunk_concurrency = 1

    @property
    def max_chunk_sec(self) -> float:
        """Return 610s when ffmpeg is available for 32 kbps MP3 compression, else 180s WAV fallback."""
        try:
            exe = audio_proc.resolve_ffmpeg_bin(env=self.env)
        except (AudioError, OSError):
            return CODEX_CLI_ASR_MAX_CHUNK_SEC
        return SINGLE_HOP_MAX_CHUNK_SEC if exe else CODEX_CLI_ASR_MAX_CHUNK_SEC

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials,
        *,
        env: Mapping[str, str] | None = None,
        transport: HttpTransport | None = None,
        runtime_dir: Path | None = None,
        fast: bool | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
    ) -> None:
        super().__init__(
            cfg, creds, env=env, transport=transport,
            clock_fn=clock_fn, sleep_fn=sleep_fn, rand_fn=rand_fn,
        )
        if cfg.asr.base_url.strip():
            raise ConfigError("asr.base_url is not allowed when asr.provider is 'codex-cli'")
        if cfg.asr.api_key_env.strip():
            raise ConfigError("asr.api_key_env is not allowed when asr.provider is 'codex-cli'")
        if cfg.refiner.force_on_single_hop:
            raise ConfigError("refiner.force_on_single_hop=true is incompatible with asr.provider='codex-cli'")
        validate_effort_value(cfg.asr.effort, "asr.effort", allow_empty=True)
        self._engine = CodexCliRefiner(
            cfg, creds, env=self.env, runtime_dir=runtime_dir, fast=fast,
            clock_fn=clock_fn, sleep_fn=sleep_fn, rand_fn=rand_fn, audio_mode=True,
        )

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | Mapping[str, Any] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
        allow_fast: bool | None = None,
    ) -> AsrResult:
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        requested_model = self.cfg.asr.effective_model("codex-cli")
        validate_effort_value(self.cfg.asr.effort, "asr.effort", allow_empty=True)

        def _empty(latency_ms: int = 0, ctx_chars: int = 0, ctx_chunks: int = 0) -> AsrResult:
            return AsrResult(
                text="", provider=self.provider_name, model=requested_model,
                latency_ms=latency_ms, is_single_hop_refined=True,
                context_chars=ctx_chars, context_chunks=ctx_chunks,
            )

        if not wav_bytes or (eff_cancelled is not None and eff_cancelled()):
            return _empty()
        eff_timeout = effective_single_hop_timeout_sec(self.cfg.asr.timeout_sec, wav_bytes)
        t0, overall_deadline = self._resolve_deadline(eff_timeout, deadline, stage="transcribe")

        prep = _prepare_local_cli_single_hop_inputs(self.cfg, context, env=self.env)

        audio_bytes, audio_fmt = _prepare_single_hop_audio(
            wav_bytes,
            timeout_sec=min(15.0, max(0.05, overall_deadline - self.clock_fn())),
            bitrate_kbps=CODEX_CLI_AUDIO_MP3_BITRATE_KBPS,
            env=self.env,
            is_cancelled=eff_cancelled,
            cancel_token=cancel_token,
        )
        if eff_cancelled is not None and eff_cancelled():
            return _empty(
                max(0, int(round((self.clock_fn() - t0) * 1000))),
                prep.context_chars,
                prep.context_chunks,
            )

        if audio_fmt == "wav":
            wav_dur = _try_read_wav_duration_sec(wav_bytes)
            if wav_dur is None:
                wav_dur = max(0.0, (len(wav_bytes) - 44) / 32000.0)
            if wav_dur > CODEX_CLI_ASR_MAX_CHUNK_SEC:
                raise AsrRechunkRequiredError(
                    CODEX_CLI_ASR_MAX_CHUNK_SEC,
                    f"codex-cli uncompressed WAV fallback ({wav_dur:.1f}s) exceeds "
                    f"{CODEX_CLI_ASR_MAX_CHUNK_SEC:.0f}s limit; re-chunking required",
                )

        audio_data_url = f"data:audio/{audio_fmt};base64,{base64.b64encode(audio_bytes).decode('ascii')}"
        try:
            return self._engine.transcribe_audio(
                audio_data_url,
                context_blocks=prep.blocks,
                personal_log_blocks=prep.personal_log_blocks,
                dynamic_tail=prep.dynamic_tail,
                mode=prep.mode,
                session_key=prep.ctx.session_key,
                general_app_bucket=prep.ctx.general_app_bucket,
                general_history_eviction_epoch=prep.ctx.general_history_eviction_epoch,
                origin_drifted=prep.ctx.origin_drifted,
                isolate_session=prep.ctx.isolate_session,
                allow_fast=(allow_fast is not False)
                and (prep.ctx.allow_fast is not False)
                and (not prep.ctx.isolate_session),
                timeout_sec=eff_timeout,
                deadline=overall_deadline,
                context_chars=prep.context_chars,
                context_chunks=prep.context_chunks,
                input_has_prior=prep.input_has_prior,
                has_vocabulary_hints=prep.sent_vocab_hints,
                normalize_fn=lambda raw: _normalize_single_hop_text(
                    raw,
                    strip_vocab_echo=prep.sent_vocab_hints,
                    sent_tail_vocab=prep.sent_tail_vocab_txt,
                    sent_skills_line=prep.sent_skills_txt,
                ),
                is_cancelled=is_cancelled,
                cancel_token=cancel_token,
                t0=t0,
            )
        except CodexCliAudioError as exc:
            raise self._fail(
                str(exc), retry_kind=exc.retry_kind, retries_used=exc.retries_used,
                retry_reason=exc.retry_reason, retry_reasons=exc.retry_reasons,
                request_sent=exc.request_sent,
            ) from None

    def drop_audio_thread(
        self, context: AsrContext | Mapping[str, Any] | None = None
    ) -> bool:
        """Evict and immediately unsubscribe the ``:audio`` thread slot for ``context``."""
        ctx = _coerce_context(context, env=self.env)
        return self._engine.drop_audio_thread(
            mode=ctx.mode,
            session_key=ctx.session_key,
            general_app_bucket=ctx.general_app_bucket,
            origin_drifted=ctx.origin_drifted,
            isolate_session=ctx.isolate_session,
        )

    def prepare_session(self, session_key: str = "") -> None:
        self._engine.prepare_session(session_key)

    def probe_ping(
        self, *, timeout_sec: float = 30.0, cancel_token: CancelToken | None = None
    ) -> tuple[str, int, str]:
        return self._engine.probe_ping(
            timeout_sec=timeout_sec, cancel_token=cancel_token, allow_inference=False
        )

    def runtime_status(self) -> CodexRuntimeStatus | None:
        return self._engine.runtime_status()

    def set_runtime_status_listener(
        self, listener: Callable[[CodexRuntimeStatus], None] | None
    ) -> None:
        self._engine.set_runtime_status_listener(listener)

    def evict_connections(self) -> int:
        return self._engine.evict_connections()

    def close(self) -> None:
        self._engine.close()


class AgyAudioProvider(BaseAsrProvider):
    """Explicit opt-in single-hop ASR provider delegating native audio turns to ``AgyRefiner``."""

    provider_name = "agy"
    single_hop = True
    supports_general_history = True
    reports_used_prior_session = True
    supports_deadline = True
    max_chunk_concurrency = 1

    @property
    def max_chunk_sec(self) -> float:
        """Return 610s when ffmpeg is available for 32 kbps MP3 compression, else 180s WAV fallback."""
        try:
            exe = audio_proc.resolve_ffmpeg_bin(env=self.env)
        except (AudioError, OSError):
            return AGY_ASR_MAX_CHUNK_SEC
        return SINGLE_HOP_MAX_CHUNK_SEC if exe else AGY_ASR_MAX_CHUNK_SEC

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials,
        *,
        env: Mapping[str, str] | None = None,
        transport: HttpTransport | None = None,
        runtime_dir: Path | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
    ) -> None:
        super().__init__(
            cfg,
            creds,
            env=env,
            transport=transport,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
            rand_fn=rand_fn,
        )
        if cfg.asr.base_url.strip():
            raise ConfigError("asr.base_url is not allowed when asr.provider is 'agy'")
        if cfg.asr.api_key_env.strip():
            raise ConfigError("asr.api_key_env is not allowed when asr.provider is 'agy'")
        if cfg.refiner.force_on_single_hop:
            raise ConfigError(
                "refiner.force_on_single_hop=true is incompatible with asr.provider='agy'"
            )
        if not is_allowed_agy_audio_model(cfg.asr.model):
            raise ConfigError(
                f"unsupported agy audio model {cfg.asr.model.strip()!r} "
                "(only Gemini models are allowed; Claude and Orchestrator models are rejected)"
            )
        validate_effort_value(cfg.asr.effort, "asr.effort", allow_empty=True)
        self._engine = AgyRefiner(
            cfg,
            creds,
            env=self.env,
            runtime_dir=runtime_dir,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
            rand_fn=rand_fn,
            audio_mode=True,
        )

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | Mapping[str, Any] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
        allow_fast: bool | None = None,
    ) -> AsrResult:
        _ = allow_fast
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        requested_model = self.cfg.asr.effective_model("agy")
        validate_effort_value(self.cfg.asr.effort, "asr.effort", allow_empty=True)

        def _empty(latency_ms: int = 0, ctx_chars: int = 0, ctx_chunks: int = 0) -> AsrResult:
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=requested_model,
                latency_ms=latency_ms,
                is_single_hop_refined=True,
                context_chars=ctx_chars,
                context_chunks=ctx_chunks,
                used_fast=False,
            )

        if not wav_bytes or (eff_cancelled is not None and eff_cancelled()):
            return _empty()
        eff_timeout = effective_single_hop_timeout_sec(self.cfg.asr.timeout_sec, wav_bytes)
        t0, overall_deadline = self._resolve_deadline(eff_timeout, deadline, stage="transcribe")

        prep = _prepare_local_cli_single_hop_inputs(self.cfg, context, env=self.env)

        audio_bytes, audio_fmt = _prepare_single_hop_audio(
            wav_bytes,
            timeout_sec=min(15.0, max(0.05, overall_deadline - self.clock_fn())),
            bitrate_kbps=AGY_AUDIO_MP3_BITRATE_KBPS,
            env=self.env,
            is_cancelled=eff_cancelled,
            cancel_token=cancel_token,
        )
        if eff_cancelled is not None and eff_cancelled():
            return _empty(
                max(0, int(round((self.clock_fn() - t0) * 1000))),
                prep.context_chars,
                prep.context_chunks,
            )

        wav_dur = _try_read_wav_duration_sec(wav_bytes)
        if wav_dur is None:
            wav_dur = max(0.0, (len(wav_bytes) - 44) / 32000.0)
        if audio_fmt == "wav" and wav_dur > AGY_ASR_MAX_CHUNK_SEC:
            raise AsrRechunkRequiredError(
                AGY_ASR_MAX_CHUNK_SEC,
                f"agy uncompressed WAV fallback ({wav_dur:.1f}s) exceeds "
                f"{AGY_ASR_MAX_CHUNK_SEC:.0f}s limit; re-chunking required",
            )

        mime_type = "audio/mpeg" if audio_fmt == "mp3" else f"audio/{audio_fmt}"
        audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
        try:
            return self._engine.transcribe_audio(
                audio_b64,
                mime_type=mime_type,
                audio_duration_sec=wav_dur,
                context_blocks=prep.blocks,
                personal_log_blocks=prep.personal_log_blocks,
                dynamic_tail=prep.dynamic_tail,
                mode=prep.mode,
                session_key=prep.ctx.session_key,
                general_app_bucket=prep.ctx.general_app_bucket,
                general_history_eviction_epoch=prep.ctx.general_history_eviction_epoch,
                origin_drifted=prep.ctx.origin_drifted,
                isolate_session=prep.ctx.isolate_session,
                allow_fast=False,
                timeout_sec=eff_timeout,
                deadline=overall_deadline,
                context_chars=prep.context_chars,
                context_chunks=prep.context_chunks,
                input_has_prior=prep.input_has_prior,
                has_vocabulary_hints=prep.sent_vocab_hints,
                normalize_fn=lambda raw: _normalize_single_hop_text(
                    raw,
                    strip_vocab_echo=prep.sent_vocab_hints,
                    sent_tail_vocab=prep.sent_tail_vocab_txt,
                    sent_skills_line=prep.sent_skills_txt,
                ),
                is_cancelled=is_cancelled,
                cancel_token=cancel_token,
                t0=t0,
            )
        except AgyAudioError as exc:
            raise self._fail(
                str(exc),
                retry_kind=exc.retry_kind,
                retries_used=exc.retries_used,
                retry_reason=exc.retry_reason,
                retry_reasons=exc.retry_reasons,
                request_sent=exc.request_sent,
            ) from None

    def drop_audio_thread(
        self, context: AsrContext | Mapping[str, Any] | None = None
    ) -> bool:
        """Evict and immediately close/hot-clean the ``:audio`` session slot for ``context``."""
        ctx = _coerce_context(context, env=self.env)
        return self._engine.drop_audio_thread(
            mode=ctx.mode,
            session_key=ctx.session_key,
            general_app_bucket=ctx.general_app_bucket,
            origin_drifted=ctx.origin_drifted,
            isolate_session=ctx.isolate_session,
        )

    def prepare_session(self, session_key: str = "") -> None:
        self._engine.prepare_session(session_key)

    def probe_ping(
        self, *, timeout_sec: float = 30.0, cancel_token: CancelToken | None = None
    ) -> tuple[str, int, str]:
        return self._engine.probe_ping(
            timeout_sec=timeout_sec, cancel_token=cancel_token, allow_inference=False
        )

    def evict_connections(self) -> int:
        return self._engine.evict_connections()

    def close(self) -> None:
        self._engine.close()


# ---------------------------------------------------------------------------
# Factory & top-level convenience entry point
# ---------------------------------------------------------------------------


def create_asr_provider(
    cfg: Config,
    creds: ProviderCredentials | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
    runtime_dir: Path | None = None,
    resolved_provider: str | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    rand_fn: Callable[[], float] = random.random,
) -> BaseAsrProvider:
    eff_env = os.environ if env is None else env
    validate_effort_value(cfg.asr.effort, "asr.effort", allow_empty=True)
    eff_creds = creds if creds is not None else resolve_credentials(cfg, eff_env)
    if resolved_provider is not None and resolved_provider.strip():
        cand_p = normalize_asr_provider(resolved_provider)
        if cand_p == "auto":
            provider_name = select_asr_provider(cfg, eff_creds)
        elif cand_p not in VALID_ASR_PROVIDERS:
            raise ConfigError(
                f"asr.provider must be one of {sorted(VALID_ASR_PROVIDERS)}, got {resolved_provider!r}"
            )
        else:
            provider_name = cand_p
    else:
        provider_name = select_asr_provider(cfg, eff_creds)
    if provider_name == "openai-compatible" and not cfg.asr.base_url.strip():
        raise ConfigError(
            "asr.base_url must be explicitly set when asr.provider is 'openai-compatible' "
            "(use asr.provider='openai' for the official OpenAI API)"
        )

    eff_model = cfg.asr.effective_model(provider_name)
    resolved_api = resolve_asr_api(
        provider_name,
        eff_model,
        cfg.asr.api,
        cfg.asr.base_url,
    )

    kwargs: dict[str, Any] = {
        "env": eff_env,
        "transport": transport,
        "clock_fn": clock_fn,
        "sleep_fn": sleep_fn,
        "rand_fn": rand_fn,
    }
    if provider_name == "agy":
        return AgyAudioProvider(cfg, eff_creds, runtime_dir=runtime_dir, **kwargs)
    if provider_name == "codex-cli":
        return CodexCliAudioProvider(cfg, eff_creds, runtime_dir=runtime_dir, **kwargs)
    if provider_name == "dashscope":
        if is_dashscope_omni_chat_model(eff_model, cfg.asr.base_url):
            return ChatAudioAsrProvider(cfg, eff_creds, provider_name="dashscope", **kwargs)
        return DashScopeAsrProvider(cfg, eff_creds, **kwargs)
    if provider_name == "doubao":
        return DoubaoAsrProvider(cfg, eff_creds, **kwargs)
    if provider_name == "deepseek":
        return DeepSeekAsrProvider(cfg, eff_creds, **kwargs)
    if provider_name == "gemini" and is_gemini_native_url(cfg.asr.base_url):
        return GeminiAudioProvider(cfg, eff_creds, **kwargs)
    if resolved_api == "chat-completions":
        return ChatAudioAsrProvider(cfg, eff_creds, provider_name=provider_name, **kwargs)
    if resolved_api == "audio-transcriptions":
        if provider_name == "openrouter":
            return OpenRouterASRProvider(cfg, eff_creds, **kwargs)
        return AudioTranscriptionsAsrProvider(
            cfg, eff_creds, provider_name=provider_name, **kwargs
        )
    raise AsrError(f"unsupported ASR provider/api: {provider_name!r}/{resolved_api!r}", env=eff_env, cfg=cfg)


def transcribe(
    wav_bytes: bytes,
    cfg: Config,
    *,
    creds: ProviderCredentials | None = None,
    context: AsrContext | Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    rand_fn: Callable[[], float] = random.random,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
) -> AsrResult:
    """Top-level transcribe entry point fixed across Chunk 1 and Chunk 2."""
    provider = create_asr_provider(
        cfg,
        creds,
        env=env,
        transport=transport,
        clock_fn=clock_fn,
        sleep_fn=sleep_fn,
        rand_fn=rand_fn,
    )
    try:
        return provider.transcribe(
            wav_bytes,
            context=context,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
        )
    finally:
        provider.close()
