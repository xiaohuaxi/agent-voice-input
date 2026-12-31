"""Stage 2 text refiner factory, lightweight HTTP providers, and API-key inference probes."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import random
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from . import config as _config_mod
from .config import (
    Config,
    ConfigError,
    OPENAI_DEFAULT_BASE_URL,
    ProviderCredentials,
    REFINER_PROVIDER_ALIASES,
    VALID_REFINER_PROVIDERS,
    _host_matches_domain,
    redact_secrets,
    resolve_credentials,
    resolve_deepseek_endpoint_url,
    resolve_oauth_auth_dir,
    select_refiner_provider,
    validate_effort_value,
)
from .http_retry import (
    classify_http_error_category,
    classify_http_failure,
    extract_http_error_fields,
    format_http_error_summary,
)
from .http_transport import (
    CancelToken,
    HttpRequest,
    HttpResponse,
    HttpTransport,
)
from .inline_hotwords import RecentUtterance
from .llm_common import (
    AsrResult,
    GEMINI_DEFAULT_BASE_URL,
    _GEMINI_BLOCKED_FINISH_REASONS,
    _TokenUsageTuple,
    _extract_gemini_usage,
    _extract_token_usage,
    _is_openai_reasoning_model,
    apply_chat_effort_params,
    build_gemini_generation_config,
    extract_chat_choice_policy_block,
    extract_chat_message_text,
    extract_openai_compat_error,
    openrouter_cache_breakpoints,
    sanitize_gemini_block_reason,
)
from .refiner_agy import AgyRefiner
from .refiner_codex_cli import CodexCliRefiner
from .refiner_core import (
    BaseRefiner,
    NoopRefiner,
    RefinerResult,
    _HttpTransportRefiner,
    _RefinerAttemptError,
    _cancel_fallback_kind,
    _derive_session_uuid,
    _fallback_result,
    _is_codex_model_unsupported_text,
    _is_forbidden_chatgpt_backend_api_url,
    _resolve_refiner_api_key,
    _sanitize_probe_excerpt,
    _unpack,
    prepare_refiner_turn,
)
from .refiner_responses import (
    OpenAIResponsesRefiner,
    _build_responses_url,
    _probe_responses_non_streaming,
)
from .session_ctx import SessionTracker

def _build_gemini_contents(
    context_blocks: Sequence[str], final_block: str
) -> list[dict[str, Any]]:
    """Build native Gemini ``contents`` as a single ``user`` turn with ordered text parts."""
    return [
        {
            "role": "user",
            "parts": [*({"text": blk} for blk in context_blocks), {"text": final_block}],
        }
    ]


class GeminiRefiner(_HttpTransportRefiner):
    """Stage 2 text refiner backed by Google Gemini native ``:generateContent``."""

    provider_name = "gemini"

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
        recent_utterances: Sequence[RecentUtterance] = (),
        allow_fast: bool = True,
    ) -> RefinerResult:
        _ = allow_fast
        model = self.cfg.refiner.effective_model("gemini")
        validate_effort_value(self.cfg.refiner.effort, "refiner.effort", allow_empty=True)
        gen_cfg = build_gemini_generation_config(
            model, self.cfg.refiner.effective_effort("gemini"), temperature=0.1
        )
        clean_draft, single_hop = _unpack(asr_input)
        if not clean_draft or (single_hop and not self.cfg.refiner.force_on_single_hop):
            return NoopRefiner().refine(asr_input, mode=mode)
        t0 = self.clock_fn()
        if c_kind := _cancel_fallback_kind(cancel_token, is_cancelled):
            return _fallback_result(clean_draft, self.provider_name, model, t0, self.clock_fn, c_kind)
        secrets: tuple[str, ...] = tuple(self.creds.all_secret_values())
        try:
            key = _resolve_refiner_api_key(self.cfg, self.creds, "gemini")
        except Exception as exc:
            warn = redact_secrets(str(exc), self.env, cfg=self.cfg, extra_secrets=secrets)
            return _fallback_result(clean_draft, self.provider_name, model, t0, self.clock_fn, "asr_draft", warn)

        secrets = (*secrets, key)
        base = (self.cfg.refiner.effective_base_url("gemini").strip() or GEMINI_DEFAULT_BASE_URL).rstrip("/")
        model_path = model if model.startswith("models/") else f"models/{model}"
        url = f"{base}/{model_path}:generateContent"
        if _is_forbidden_chatgpt_backend_api_url(url):
            return _fallback_result(
                clean_draft,
                self.provider_name,
                model,
                t0,
                self.clock_fn,
                "asr_draft",
                "refusing forbidden chatgpt.com/backend-api/* URL",
            )
        turn = prepare_refiner_turn(
            self.cfg, clean_draft, session_key=session_key, tracker=tracker,
            fallback_context=fallback_context, mode=mode, workspace_cwd=workspace_cwd,
            vocabulary_hints=vocabulary_hints, unbound_prior_chunk=unbound_prior_chunk,
            tail_vocabulary=tail_vocabulary, recalled_vocabulary=recalled_vocabulary,
            general_history=general_history, recent_utterances=recent_utterances,
        )
        payload = {
            "systemInstruction": {"parts": [{"text": turn.system_prompt}]},
            "contents": _build_gemini_contents(turn.context_blocks, turn.final_block),
            "generationConfig": gen_cfg,
        }

        def _parse(resp: HttpResponse) -> tuple[str, _TokenUsageTuple]:
            try:
                data, non_json = resp.json(), False
            except ValueError:
                data, non_json = {}, True
            if non_json or resp.status != 200 or (data.get("error") and not data.get("candidates")):
                raw_txt = resp.text().strip() if non_json else ""
                err_code, err_type, err_msg = extract_http_error_fields(raw_txt, data)
                rkind, rafter, is_conc = classify_http_failure(
                    "gemini",
                    resp.status,
                    resp.headers,
                    data,
                    non_json=non_json,
                    api_code=err_code,
                    api_msg=err_msg,
                )
                cat = classify_http_error_category(
                    resp.status,
                    non_json=non_json,
                    error_code=err_code,
                    error_type=err_type,
                    error_message=err_msg,
                    retry_kind=rkind,
                )
                raise _RefinerAttemptError(
                    format_http_error_summary(resp.status, cat),
                    retry_kind=rkind,
                    retry_after_sec=rafter,
                    is_concurrency_limit=is_conc,
                )
            if isinstance(pf := data.get("promptFeedback"), Mapping) and pf.get("blockReason"):
                block_reason = sanitize_gemini_block_reason(pf.get("blockReason"))
                raise _RefinerAttemptError(
                    f"Gemini generateContent blocked ({block_reason})",
                    retry_kind="never",
                )
            cands = data.get("candidates")
            cand0 = cands[0] if isinstance(cands, list) and cands and isinstance(cands[0], dict) else {}
            fin = str(cand0.get("finishReason") or "").strip().upper()
            if fin in _GEMINI_BLOCKED_FINISH_REASONS:
                raise _RefinerAttemptError(f"Gemini generateContent blocked ({fin})", retry_kind="never")
            parts = ((cand0.get("content") or {}).get("parts") or []) if cand0 else []
            out_txt = "".join(
                p["text"] for p in parts if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
            ).strip()
            if not out_txt:
                raise _RefinerAttemptError("empty Gemini generateContent text", retry_kind="transient")
            return out_txt, _extract_gemini_usage(data)

        return self._send_http(
            model=model,
            clean_draft=clean_draft,
            url=url,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            payload=payload,
            secrets=secrets,
            pacer_secret=key,
            t0=t0,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
            parse_fn=_parse,
            context_chars=turn.context_chars,
            context_chunks=turn.context_chunks,
            used_prior_session=turn.used_prior_session,
            has_vocabulary_hints=turn.has_vocabulary_hints,
            has_personal_history=turn.has_personal_history,
            inline_hotwords_recent_utterances=turn.grounding_recent,
        )


class OpenAICompatibleRefiner(_HttpTransportRefiner):
    provider_name = "openai-compatible"

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials | None = None,
        *,
        provider_name: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(cfg, creds, **kwargs)
        resolved_prov = (provider_name or cfg.refiner.provider or "openai-compatible").strip().lower()
        self.provider_name = resolved_prov
        if resolved_prov == "openai-compatible":
            if not cfg.refiner.base_url.strip():
                raise ConfigError("refiner.base_url must be explicitly set when refiner.provider is 'openai-compatible'")
            if not cfg.refiner.model.strip():
                raise ConfigError("refiner.model must be explicitly set when refiner.provider is 'openai-compatible'")
        self._default_session_uuid = str(uuid.uuid4())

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
        recent_utterances: Sequence[RecentUtterance] = (),
        allow_fast: bool = True,
    ) -> RefinerResult:
        _ = allow_fast
        model = self.cfg.refiner.effective_model(self.provider_name)
        if self.provider_name == "openai-compatible":
            if not self.cfg.refiner.base_url.strip():
                raise ConfigError("refiner.base_url must be explicitly set when refiner.provider is 'openai-compatible'")
            if not model.strip():
                raise ConfigError("refiner.model must be explicitly set when refiner.provider is 'openai-compatible'")
        validate_effort_value(self.cfg.refiner.effort, "refiner.effort", allow_empty=True)
        eff = self.cfg.refiner.effective_effort(self.provider_name)
        clean_draft, single_hop = _unpack(asr_input)
        if not clean_draft or (single_hop and not self.cfg.refiner.force_on_single_hop):
            return NoopRefiner().refine(asr_input, mode=mode)
        t0 = self.clock_fn()
        if c_kind := _cancel_fallback_kind(cancel_token, is_cancelled):
            return _fallback_result(clean_draft, self.provider_name, model, t0, self.clock_fn, c_kind)
        secrets: tuple[str, ...] = tuple(self.creds.all_secret_values())
        try:
            if self.provider_name == "deepseek":
                url = resolve_deepseek_endpoint_url(
                    self.cfg.refiner.effective_base_url(self.provider_name),
                    "/chat/completions",
                )
            else:
                base = (
                    self.cfg.refiner.effective_base_url(self.provider_name).strip()
                    or OPENAI_DEFAULT_BASE_URL
                ).rstrip("/")
                url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
            if _is_forbidden_chatgpt_backend_api_url(url):
                raise ConfigError("refusing forbidden chatgpt.com/backend-api/* URL")
            key = _resolve_refiner_api_key(self.cfg, self.creds, self.provider_name, url)
        except Exception as exc:
            warn = redact_secrets(str(exc), self.env, cfg=self.cfg, extra_secrets=secrets)
            return _fallback_result(clean_draft, self.provider_name, model, t0, self.clock_fn, "asr_draft", warn)

        if key:
            secrets = (*secrets, key)
        turn = prepare_refiner_turn(
            self.cfg, clean_draft, session_key=session_key, tracker=tracker,
            fallback_context=fallback_context, mode=mode, workspace_cwd=workspace_cwd,
            vocabulary_hints=vocabulary_hints, unbound_prior_chunk=unbound_prior_chunk,
            tail_vocabulary=tail_vocabulary, recalled_vocabulary=recalled_vocabulary,
            general_history=general_history, recent_utterances=recent_utterances,
        )
        bps = set(openrouter_cache_breakpoints(self.provider_name, model, context_blocks=turn.context_blocks))
        if bps:
            user_content: str | list[dict[str, Any]] = [
                *(
                    {
                        "type": "text",
                        "text": blk,
                        **({"cache_control": {"type": "ephemeral"}} if idx in bps else {}),
                    }
                    for idx, blk in enumerate(turn.context_blocks)
                ),
                {"type": "text", "text": turn.final_block},
            ]
        else:
            user_content = "\n\n".join((*turn.context_blocks, turn.final_block))
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})}
        payload: dict[str, Any] = {
            "model": model,
            "stream": False,
            "messages": [
                {"role": "system", "content": turn.system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if not _is_openai_reasoning_model(model):
            payload["temperature"] = 0.1
        session_uuid = _derive_session_uuid(
            session_key or (f"ws:{workspace_cwd}" if workspace_cwd else ""),
            self._default_session_uuid,
        )
        if self.provider_name == "openrouter" and _host_matches_domain(url, "openrouter.ai"):
            payload["session_id"] = session_uuid
        apply_chat_effort_params(
            payload,
            provider=self.provider_name,
            model=model,
            effort=eff,
            base_url=url,
        )

        def _parse(resp: HttpResponse) -> tuple[str, _TokenUsageTuple]:
            try:
                data, non_json = resp.json(), False
            except ValueError:
                data, non_json = {}, True
            if not non_json and resp.status == 200:
                choice_block = extract_chat_choice_policy_block(data)
                if choice_block == "refusal":
                    raise _RefinerAttemptError("refiner output blocked by refusal", retry_kind="never")
                if choice_block:
                    raise _RefinerAttemptError(f"refiner output blocked ({choice_block})", retry_kind="never")
            compat_err = None if non_json else extract_openai_compat_error(data)
            if non_json or resp.status != 200 or compat_err is not None:
                raw_txt = resp.text().strip() if non_json else ""
                err_code, err_type, raw_msg = extract_http_error_fields(raw_txt, data)
                if not raw_msg and compat_err is not None:
                    raw_msg = compat_err[1]
                rkind, rafter, is_conc = classify_http_failure(
                    self.provider_name,
                    resp.status,
                    resp.headers,
                    data,
                    non_json=non_json,
                    api_code=err_code,
                    api_msg=raw_msg,
                )
                cat = classify_http_error_category(
                    resp.status,
                    non_json=non_json,
                    error_code=err_code,
                    error_type=err_type,
                    error_message=raw_msg,
                    retry_kind=rkind,
                )
                raise _RefinerAttemptError(
                    format_http_error_summary(resp.status, cat),
                    retry_kind=rkind,
                    retry_after_sec=rafter,
                    is_concurrency_limit=is_conc,
                )
            if not (out_txt := extract_chat_message_text(data)):
                raise _RefinerAttemptError("empty choices[0].message.content", retry_kind="transient")
            return out_txt, _extract_token_usage(data, default_zero_details=False)

        return self._send_http(
            model=model,
            clean_draft=clean_draft,
            url=url,
            headers=headers,
            payload=payload,
            secrets=secrets,
            pacer_secret=key,
            t0=t0,
            is_cancelled=is_cancelled,
            cancel_token=cancel_token,
            parse_fn=_parse,
            context_chars=turn.context_chars,
            context_chunks=turn.context_chunks,
            used_prior_session=turn.used_prior_session,
            has_vocabulary_hints=turn.has_vocabulary_hints,
            has_personal_history=turn.has_personal_history,
            inline_hotwords_recent_utterances=turn.grounding_recent,
        )


def probe_api_key_refiner_inference(
    *,
    provider: str,
    cfg: Config,
    creds: ProviderCredentials,
    env: Mapping[str, str],
    base_url: str,
    api_key: str,
    target_model: str,
    transport: HttpTransport,
    timeout_sec: float = 30.0,
    auth_hint: str = "",
    cancel_token: CancelToken | None = None,
) -> tuple[str, int, str]:
    """Run a minimal non-streaming pure-text inference probe for API-key refiner providers (no fallback/Fast)."""
    t0 = time.monotonic()
    budget = max(0.2, float(timeout_sec))
    deadline = t0 + budget
    prov = provider.strip().lower()
    eff_model = (target_model or "").strip() or cfg.refiner.effective_model(prov)
    extra_sec = tuple(s for s in (*creds.all_secret_values(), api_key) if s)
    try:
        validate_effort_value(cfg.refiner.effort, "refiner.effort", allow_empty=True)
        eff_effort = cfg.refiner.effective_effort(prov)
        eff_api = cfg.refiner.effective_api(prov)
        if eff_api == "responses":
            url = _build_responses_url(
                base_url,
                default_base_url=OPENAI_DEFAULT_BASE_URL,
                provider_name=prov,
            )
            return _probe_responses_non_streaming(
                provider=prov,
                cfg=cfg,
                env=env,
                url=url,
                api_key=api_key,
                target_model=eff_model,
                effort=eff_effort,
                transport=transport,
                t0=t0,
                deadline=deadline,
                extra_secrets=extra_sec,
                auth_hint=auth_hint,
                cancel_token=cancel_token,
            )

        if eff_api == "gemini":
            base = (base_url.strip() or GEMINI_DEFAULT_BASE_URL).rstrip("/")
            model_path = eff_model if eff_model.startswith("models/") else f"models/{eff_model}"
            url = f"{base}/{model_path}:generateContent"
            if _is_forbidden_chatgpt_backend_api_url(url):
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                return (
                    "FAIL",
                    ms,
                    "FAIL (invalid refiner.base_url: chatgpt.com/backend-api/* is not supported; "
                    "clear refiner.base_url or use refiner.provider = 'chatgpt' with 'agent-voice-input auth login')",
                )
            gen_cfg = build_gemini_generation_config(eff_model, eff_effort, temperature=0.0)
            payload: dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": "Reply OK"}]}],
                "generationConfig": gen_cfg,
            }
            headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
            resp = transport(
                HttpRequest(
                    url=url,
                    method="POST",
                    headers=headers,
                    body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    timeout_sec=budget,
                    connect_timeout_sec=budget,
                    deadline=deadline,
                    cancel_token=cancel_token,
                )
            )
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            raw_text = resp.text().strip()
            try:
                parsed = resp.json() if resp.body else {}
                non_json = not isinstance(parsed, Mapping)
                data: Mapping[str, Any] = parsed if isinstance(parsed, Mapping) else {}
            except ValueError:
                data, non_json = {}, True
            if resp.status in (401, 403):
                if resp.status == 403:
                    p_code, p_type, p_msg = extract_http_error_fields(raw_text, data)
                    if (
                        classify_http_error_category(
                            resp.status,
                            non_json=non_json,
                            error_code=p_code,
                            error_type=p_type,
                            error_message=p_msg,
                        )
                        == "content_policy"
                    ):
                        excerpt = _sanitize_probe_excerpt(p_msg, env, cfg=cfg, extra_secrets=extra_sec)
                        sfx = f": {excerpt}" if excerpt else ""
                        return "FAIL", ms, f"FAIL (HTTP 403 (content_policy), {ms}ms{sfx})"
                hint_sfx = f"; {auth_hint}" if auth_hint else ""
                return "FAIL", ms, f"FAIL (HTTP {resp.status} unauthorized, {ms}ms{hint_sfx})"
            if non_json or resp.status != 200 or (data.get("error") and not data.get("candidates")):
                raw_err = data.get("error") if isinstance(data, Mapping) else None
                err_dict = raw_err if isinstance(raw_err, Mapping) else {}
                ext_code, ext_type, ext_msg = extract_http_error_fields(raw_text, data)
                err_msg = str(err_dict.get("message") or ext_msg or raw_text)
                excerpt = _sanitize_probe_excerpt(err_msg, env, cfg=cfg, extra_secrets=extra_sec)
                err_status = str(err_dict.get("status") or ext_code or "").strip()
                err_cat = classify_http_error_category(
                    resp.status,
                    non_json=non_json,
                    error_code=err_status,
                    error_type=ext_type,
                    error_message=err_msg,
                )
                if err_cat == "content_policy":
                    sfx = f": {excerpt}" if excerpt else ""
                    return "FAIL", ms, f"FAIL (HTTP {resp.status} (content_policy), {ms}ms{sfx})"
                is_gemini_404_model = (
                    not non_json
                    and resp.status == 404
                    and isinstance(raw_err, Mapping)
                    and (err_status.upper() == "NOT_FOUND" or "model" in err_msg.lower())
                )
                is_model_err = is_gemini_404_model or (
                    (not non_json)
                    and (
                        err_cat == "model_not_found"
                        or _is_codex_model_unsupported_text(resp.status, err_status, err_msg)
                    )
                )
                if is_model_err:
                    return (
                        "FAIL",
                        ms,
                        f"FAIL (HTTP {resp.status}, {ms}ms: model '{eff_model}' rejected: {excerpt or 'unexpected status'})",
                    )
                return "FAIL", ms, f"FAIL (HTTP {resp.status}, {ms}ms: {excerpt or 'unexpected status'})"
            if isinstance(pf := data.get("promptFeedback"), Mapping) and pf.get("blockReason"):
                block_reason = sanitize_gemini_block_reason(pf.get("blockReason"))
                return "FAIL", ms, f"FAIL ({ms}ms: Gemini generateContent blocked ({block_reason}))"
            cands = data.get("candidates")
            cand0 = cands[0] if isinstance(cands, list) and cands and isinstance(cands[0], Mapping) else {}
            fin = str(cand0.get("finishReason") or "").strip().upper()
            if fin in _GEMINI_BLOCKED_FINISH_REASONS:
                return "FAIL", ms, f"FAIL ({ms}ms: Gemini generateContent blocked ({fin}))"
            parts = ((cand0.get("content") or {}).get("parts") or []) if cand0 else []
            out_txt = "".join(
                p["text"]
                for p in parts
                if isinstance(p, Mapping) and not p.get("thought") and isinstance(p.get("text"), str)
            ).strip()
            if not out_txt:
                return "FAIL", ms, f"FAIL ({ms}ms: empty Gemini generateContent output for model '{eff_model}')"
            return "OK", ms, f"OK ({ms}ms, live inference verified: model={eff_model})"

        # OpenAI-compatible /chat/completions (DeepSeek, DashScope, OpenRouter, custom proxies, etc.)
        if prov == "deepseek":
            url = resolve_deepseek_endpoint_url(base_url, "/chat/completions")
        else:
            base = (base_url.strip() or OPENAI_DEFAULT_BASE_URL).rstrip("/")
            url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        if _is_forbidden_chatgpt_backend_api_url(url):
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            return (
                "FAIL",
                ms,
                "FAIL (invalid refiner.base_url: chatgpt.com/backend-api/* is not supported; "
                "clear refiner.base_url or use refiner.provider = 'chatgpt' with 'agent-voice-input auth login')",
            )
        headers = {
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
        }
        chat_payload: dict[str, Any] = {
            "model": eff_model,
            "stream": False,
            "messages": [{"role": "user", "content": "Reply OK"}],
        }
        if not _is_openai_reasoning_model(eff_model):
            chat_payload["temperature"] = 0.0
        apply_chat_effort_params(
            chat_payload,
            provider=prov,
            model=eff_model,
            effort=eff_effort,
            base_url=url,
        )
        resp = transport(
            HttpRequest(
                url=url,
                method="POST",
                headers=headers,
                body=json.dumps(chat_payload, ensure_ascii=False).encode("utf-8"),
                timeout_sec=budget,
                connect_timeout_sec=budget,
                deadline=deadline,
                cancel_token=cancel_token,
            )
        )
        ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        raw_text = resp.text().strip()
        try:
            parsed = resp.json() if resp.body else {}
            non_json = not isinstance(parsed, Mapping)
            data = parsed if isinstance(parsed, Mapping) else {}
        except ValueError:
            data, non_json = {}, True
        if resp.status in (401, 403):
            if resp.status == 403:
                p_code, p_type, p_msg = extract_http_error_fields(raw_text, data)
                if (
                    classify_http_error_category(
                        resp.status,
                        non_json=non_json,
                        error_code=p_code,
                        error_type=p_type,
                        error_message=p_msg,
                    )
                    == "content_policy"
                ):
                    excerpt = _sanitize_probe_excerpt(p_msg, env, cfg=cfg, extra_secrets=extra_sec)
                    sfx = f": {excerpt}" if excerpt else ""
                    return "FAIL", ms, f"FAIL (HTTP 403 (content_policy), {ms}ms{sfx})"
            hint_sfx = f"; {auth_hint}" if auth_hint else ""
            return "FAIL", ms, f"FAIL (HTTP {resp.status} unauthorized, {ms}ms{hint_sfx})"
        if not non_json and resp.status == 200:
            choice_block = extract_chat_choice_policy_block(data)
            if choice_block == "refusal":
                return "FAIL", ms, f"FAIL ({ms}ms: refiner output blocked by refusal)"
            if choice_block:
                return "FAIL", ms, f"FAIL ({ms}ms: refiner output blocked ({choice_block}))"
        compat_err = None if non_json else extract_openai_compat_error(data)
        if non_json or resp.status != 200 or compat_err is not None:
            ext_code, ext_type, ext_msg = extract_http_error_fields(raw_text, data)
            raw_err = compat_err[0] if compat_err is not None else (data.get("error") if isinstance(data, Mapping) else None)
            err_dict = raw_err if isinstance(raw_err, Mapping) else {}
            err_code = str(err_dict.get("code") or ext_code or "").strip()
            err_type = str(ext_type or err_dict.get("type") or "").strip()
            err_msg = (
                compat_err[1]
                if compat_err is not None
                else (str(err_dict.get("message") or "") if err_dict else (ext_msg or raw_text))
            )
            excerpt = _sanitize_probe_excerpt(err_msg, env, cfg=cfg, extra_secrets=extra_sec)
            err_cat = classify_http_error_category(
                resp.status,
                non_json=non_json,
                error_code=err_code,
                error_type=err_type,
                error_message=err_msg,
            )
            if err_cat == "content_policy":
                sfx = f": {excerpt}" if excerpt else ""
                return "FAIL", ms, f"FAIL (HTTP {resp.status} (content_policy), {ms}ms{sfx})"
            is_model_err = (not non_json) and (
                err_cat == "model_not_found"
                or _is_codex_model_unsupported_text(resp.status, err_code, f"{err_code} {err_msg}")
            )
            if is_model_err:
                return (
                    "FAIL",
                    ms,
                    f"FAIL (HTTP {resp.status}, {ms}ms: model '{eff_model}' rejected: {excerpt or 'unexpected status'})",
                )
            return "FAIL", ms, f"FAIL (HTTP {resp.status}, {ms}ms: {excerpt or 'unexpected status'})"
        if not extract_chat_message_text(data):
            return "FAIL", ms, f"FAIL ({ms}ms: empty choices[0].message.content for model '{eff_model}')"
        return "OK", ms, f"OK ({ms}ms, live inference verified: model={eff_model})"
    except Exception as exc:
        ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        safe = redact_secrets(str(exc), env, cfg=cfg, extra_secrets=extra_sec)[:160]
        return "FAIL", ms, f"FAIL ({ms}ms: {safe})"


@dataclass(frozen=True)
class PipelineSnapshot:
    """Single-entry resolved Stage 1/2 pipeline snapshot (credentials + OAuth + codex-cli probe)."""

    creds: ProviderCredentials = field(repr=False)
    oauth_status: Mapping[str, Any] = field(repr=False)
    codex_cli_status: Mapping[str, Any] | None
    provider: str
    asr_provider: str = ""

    def explain(
        self,
        cfg: Config,
        env: Mapping[str, str] | None = None,
        *,
        resolved_provider: str | None = None,
        resolved_asr_provider: str | None = None,
    ) -> dict[str, Any]:
        return _config_mod.explain_pipeline_selection(
            cfg,
            creds=self.creds,
            env=env,
            oauth_status=self.oauth_status,
            codex_cli_status=self.codex_cli_status,
            resolved_asr_provider=(
                resolved_asr_provider
                if resolved_asr_provider is not None
                else (self.asr_provider or None)
            ),
            resolved_refiner_provider=(
                resolved_provider if resolved_provider is not None else self.provider
            ),
        )


def resolve_pipeline_snapshot(
    cfg: Config,
    creds: ProviderCredentials | None = None,
    env: Mapping[str, str] | None = None,
    *,
    oauth_status: Mapping[str, Any] | None = None,
    codex_timeout_sec: float | None = None,
    codex_deadline: float | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> PipelineSnapshot:
    """Resolve credentials, ChatGPT OAuth status, codex-cli probe, and ASR/refiner providers in one pass."""
    from .refiner_codex_cli import resolve_codex_cli_status

    resolved_creds = (
        creds if creds is not None else _config_mod.resolve_credentials(cfg, env=env)
    )
    resolved_oauth = (
        oauth_status
        if oauth_status is not None
        else _config_mod.inspect_chatgpt_oauth_status(env=env)
    )
    if codex_deadline is not None:
        asr_cfg = cfg.asr.canonical_provider()
        prov_cfg = _config_mod.normalize_refiner_provider(cfg.refiner.provider)
        needs_probe = (
            asr_cfg == "codex-cli"
            or prov_cfg == "codex-cli"
            or (
                prov_cfg == "auto"
                and _config_mod.needs_codex_cli_auto_probe(cfg, env, resolved_oauth)
            )
        )
        if not needs_probe:
            codex_status = None
        else:
            rem_codex = codex_deadline - clock_fn()
            if rem_codex < 0.05:
                codex_status = {
                    "state": "error",
                    "bin": "",
                    "reason": "codex CLI probe timed out before start",
                }
            else:
                eff_codex_timeout = (
                    min(float(codex_timeout_sec), rem_codex)
                    if codex_timeout_sec is not None
                    else rem_codex
                )
                codex_status = resolve_codex_cli_status(
                    cfg,
                    env=env,
                    oauth_status=resolved_oauth,
                    timeout_sec=eff_codex_timeout,
                )
    else:
        codex_status = (
            resolve_codex_cli_status(
                cfg, env=env, oauth_status=resolved_oauth, timeout_sec=codex_timeout_sec
            )
            if codex_timeout_sec is not None
            else resolve_codex_cli_status(cfg, env=env, oauth_status=resolved_oauth)
        )
    asr_provider = _config_mod.select_asr_provider(
        cfg,
        resolved_creds,
        env=env,
        oauth_status=resolved_oauth,
        codex_cli_status=codex_status,
    )
    provider = _config_mod.select_refiner_provider(
        cfg,
        resolved_creds,
        env=env,
        oauth_status=resolved_oauth,
        codex_cli_status=codex_status,
    )
    return PipelineSnapshot(
        creds=resolved_creds,
        oauth_status=resolved_oauth,
        codex_cli_status=codex_status,
        provider=provider,
        asr_provider=asr_provider,
    )


def create_refiner(
    cfg: Config,
    creds: ProviderCredentials | None = None,
    *,
    env: Mapping[str, str] | None = None,
    runtime_dir: Path | None = None,
    transport: HttpTransport | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    rand_fn: Callable[[], float] = random.random,
    resolved_provider: str | None = None,
) -> BaseRefiner:
    eff_env = os.environ if env is None else env
    eff_creds = creds or resolve_credentials(cfg, eff_env)
    if resolved_provider is not None and resolved_provider.strip():
        raw_p = resolved_provider.strip().lower()
        cand_p = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        if cand_p == "auto":
            prov = select_refiner_provider(cfg, eff_creds, env)
        elif cand_p not in VALID_REFINER_PROVIDERS:
            raise ConfigError(
                f"refiner.provider must be one of {sorted(VALID_REFINER_PROVIDERS)}, got {resolved_provider!r}"
            )
        else:
            prov = cand_p
    else:
        prov = select_refiner_provider(cfg, eff_creds, env)
    if prov == "openai-compatible":
        if not cfg.refiner.base_url.strip():
            raise ConfigError(
                "refiner.base_url must be explicitly set when refiner.provider is 'openai-compatible'"
            )
        if not cfg.refiner.model.strip():
            raise ConfigError(
                "refiner.model must be explicitly set when refiner.provider is 'openai-compatible'"
            )
    eff_api = cfg.refiner.effective_api(prov)
    if prov != "off":
        validate_effort_value(cfg.refiner.effort, "refiner.effort", allow_empty=True)
    if eff_api == "off":
        return NoopRefiner()
    common_kw: dict[str, Any] = {
        "env": env,
        "transport": transport,
        "clock_fn": clock_fn,
        "sleep_fn": sleep_fn,
        "rand_fn": rand_fn,
    }
    if prov == "chatgpt":
        auth_dir = resolve_oauth_auth_dir(env)
        return OpenAIResponsesRefiner(
            cfg,
            eff_creds,
            provider_name="chatgpt",
            auth_dir=auth_dir,
            fast=(cfg.refiner.fast is True),
            **common_kw,
        )
    if prov in ("agy", "codex-cli"):
        _config_mod.validate_local_cli_refiner_config(
            cfg, env, creds=eff_creds, resolved_provider=prov
        )
    if prov == "agy":
        return AgyRefiner(
            cfg,
            eff_creds,
            env=env,
            runtime_dir=runtime_dir,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
            rand_fn=rand_fn,
        )
    if prov == "codex-cli":
        return CodexCliRefiner(
            cfg,
            eff_creds,
            env=env,
            runtime_dir=runtime_dir,
            fast=(cfg.refiner.fast is True),
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
            rand_fn=rand_fn,
        )
    if eff_api == "gemini":
        return GeminiRefiner(cfg, eff_creds, **common_kw)
    if eff_api == "responses":
        return OpenAIResponsesRefiner(
            cfg,
            eff_creds,
            provider_name=prov,
            fast=(cfg.refiner.fast is True),
            **common_kw,
        )
    return OpenAICompatibleRefiner(cfg, eff_creds, provider_name=prov, **common_kw)
