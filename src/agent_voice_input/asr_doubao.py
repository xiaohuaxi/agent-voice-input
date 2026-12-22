"""Volcengine Doubao BigModel ASR provider (``doubao``).

Implements ``recognize/flash`` + inline-Base64 ``submit``/``query`` with
process-local slot auto-fallback cache (sole owner of ``_DOUBAO_SLOT_CACHE``
and ``_DOUBAO_SLOT_LOCK``) and dual/single-header authentication.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import uuid

from .asr_base import (
    AsrError,
    BaseAsrProvider,
    _coerce_context,
    append_asr_retry_reason,
    cap_asr_retry_reasons,
)
from .audio_proc import pack_pcm16_mono_wav
from .cancel import (
    CancelToken,
    OperationCancelled,
    combine_cancel_check as _combine_cancel_check,
    sleep_cooperative as _sleep_cooperative,
)
from .config import DOUBAO_DEFAULT_BASE_URL
from .hotwords_budget import project_stage1_hotwords
from .http_retry import (
    _header_ci,
    _is_doubao_rate_limit,
    classify_http_error_category,
    format_http_error_summary,
    make_rate_pacer_key,
)
from .http_transport import (
    HttpRequest,
    HttpResponse,
)
from .llm_common import (
    AsrContext,
    AsrResult,
    strip_lenticular_artifacts,
)


DOUBAO_AUTO_SLOT_CHAIN: tuple[tuple[str, str], ...] = (
    ("flash", "volc.bigasr.auc_turbo"),
    ("submit", "volc.seedasr.auc"),
    ("submit", "volc.bigasr.auc"),
)


def _doubao_poll_wait_sec(poll_elapsed: float) -> float:
    """Return adaptive /query poll interval (0.30s -> 0.50s -> 0.80s) to trim redundant 20000001 calls."""
    if poll_elapsed > 6.0:
        return 0.80
    if poll_elapsed > 2.0:
        return 0.50
    return 0.30

_DOUBAO_SLOT_LOCK = threading.Lock()
_DOUBAO_SLOT_CACHE: dict[str, tuple[str, str]] = {}


def reset_doubao_slot_cache() -> None:
    """Clear process-local Doubao slot cache (used in unit tests)."""
    with _DOUBAO_SLOT_LOCK:
        _DOUBAO_SLOT_CACHE.clear()


def get_cached_doubao_slot(cache_key: str) -> tuple[str, str] | None:
    with _DOUBAO_SLOT_LOCK:
        return _DOUBAO_SLOT_CACHE.get(cache_key)


def _bounded_slot_status_code(api_code: str, http_status: int) -> str:
    """Return a bounded numeric status token so upstream free text never leaks into diagnostics."""
    code = api_code.strip()
    if code.isdigit() and len(code) <= 16:
        return code
    return f"HTTP {http_status}"


class _DoubaoSlotUnavailableError(Exception):
    """Internal signal that a candidate resource_id is not granted or not allowed on endpoint."""

    def __init__(self, status_code: str) -> None:
        super().__init__(status_code)
        self.status_code = status_code


def _resolve_doubao_base_url(raw_base: str) -> str:
    b = raw_base.strip().rstrip("/")
    if not b:
        return DOUBAO_DEFAULT_BASE_URL
    parsed = urllib.parse.urlparse(b)
    if parsed.scheme and parsed.netloc and parsed.path in ("", "/"):
        return f"{b}/api/v3/auc/bigmodel"
    return b


def _build_doubao_corpus_context(ctx: AsrContext) -> str | None:
    """Build serialized Doubao corpus.context strictly within 50 words/1000 chars + 600 dialog chars."""
    hw_budget = project_stage1_hotwords(ctx, "doubao")
    hw_objs = [{"word": w} for w in hw_budget.kept]

    dialog_parts: list[str] = []
    if ctx.git_status.strip():
        dialog_parts.append(ctx.git_status.strip()[:200])
    if ctx.dialog_text.strip():
        dialog_parts.append(strip_lenticular_artifacts(ctx.dialog_text).strip())
    combined_dialog = "\n".join(dialog_parts).strip()
    if len(combined_dialog) > 600:
        combined_dialog = combined_dialog[-600:]
    ctx_data = [{"text": combined_dialog}] if combined_dialog else []

    if not hw_objs and not ctx_data:
        return None

    corpus_obj: dict[str, Any] = {
        "hotwords": hw_objs,
        "context_type": "dialog_ctx",
        "context_data": ctx_data,
    }
    return json.dumps(corpus_obj, ensure_ascii=False)


class DoubaoAsrProvider(BaseAsrProvider):
    provider_name = "doubao"
    supports_deadline = True

    def _resolve_auth(self) -> tuple[str | None, str, tuple[str, ...]]:
        key_item = self._resolve_custom_or_vendor_key(
            self.creds.doubao_key,
            "missing Doubao Speech API key (set DOUBAO_SPEECH_API_KEY; legacy aliases: DOUBAO_ASR_API_KEY / API_KEY_DOUBAO_ASR)",
        )
        # Canonical DOUBAO_SPEECH_API_KEY uses single-header X-Api-Key auth; ignore any
        # lingering legacy DOUBAO_ASR_APP_ID / APP_ID_DOUBAO_ASR to prevent 401/403 mismatches.
        if key_item.source_env.strip().upper() == "DOUBAO_SPEECH_API_KEY":
            app_id = None
        else:
            app_id = self.creds.doubao_app_id.value if self.creds.doubao_app_id is not None else None
        secrets: tuple[str, ...] = (
            (app_id, key_item.value) if app_id else (key_item.value,)
        )
        return app_id, key_item.value, secrets

    @staticmethod
    def _auth_headers(app_id: str | None, api_key: str) -> dict[str, str]:
        if app_id:
            return {
                "X-Api-App-Key": app_id,
                "X-Api-Access-Key": api_key,
            }
        return {"X-Api-Key": api_key}

    @staticmethod
    def _make_cache_key(base_url: str, app_id: str | None, api_key: str) -> str:
        digest = hashlib.sha256(f"{base_url}|{app_id or ''}|{api_key}".encode("utf-8")).hexdigest()
        return digest[:24]

    def _build_candidate_slots(self, cache_key: str) -> tuple[bool, list[tuple[str, str]]]:
        rid = (self.cfg.asr.doubao_resource_id or "auto").strip()
        explicit_mode = (self.cfg.asr.doubao_mode or "auto").strip().lower()

        if rid.lower() == "auto" or not rid:
            cached = get_cached_doubao_slot(cache_key)
            chain = list(DOUBAO_AUTO_SLOT_CHAIN)
            if explicit_mode in ("flash", "submit"):
                filtered = [slot for slot in chain if slot[0] == explicit_mode]
                if filtered:
                    chain = filtered
            if cached is not None and cached in chain:
                chain = [cached, *[slot for slot in chain if slot != cached]]
            return True, chain

        if explicit_mode in ("flash", "submit"):
            mode = explicit_mode
        else:
            mode = "flash" if rid.endswith("_turbo") else "submit"

        slots = [(mode, rid)]
        if mode == "flash" and rid == "volc.seedasr.auc_turbo":
            slots.append(("submit", "volc.seedasr.auc"))
        return False, slots

    def _remaining_timeout(
        self,
        deadline: float,
        rid: str,
        stage: str,
        secrets: Sequence[str],
        *,
        budget_sec: float | None = None,
    ) -> float:
        rem = deadline - self.clock_fn()
        if rem <= 0:
            eff_budget = float(self.cfg.asr.timeout_sec) if budget_sec is None else budget_sec
            raise self._fail(
                f"Doubao {stage} ({rid}) timed out (budget={eff_budget:.2f}s)",
                extra_secrets=secrets,
                retry_kind="never",
                request_sent=False,
            )
        return rem

    @staticmethod
    def _checkpoint_cancel(
        cancel_token: CancelToken | None,
        is_cancelled: Callable[[], bool] | None,
    ) -> None:
        if cancel_token is not None:
            cancel_token.checkpoint()
        if is_cancelled is not None and is_cancelled():
            if cancel_token is not None:
                cancel_token.checkpoint()
            raise OperationCancelled("cancelled")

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
        model = self.cfg.asr.effective_model("doubao")
        if not wav_bytes:
            return AsrResult(text="", provider=self.provider_name, model=model, latency_ms=0)
        if deadline is not None and self.clock_fn() >= deadline:
            raise self._fail(
                "Doubao ASR timed out before request preparation",
                retry_kind="never",
                retry_reason="budget_timeout",
                request_sent=False,
            )

        app_id, api_key, secrets = self._resolve_auth()
        base_url = _resolve_doubao_base_url(self.cfg.asr.base_url)
        cache_key = self._make_cache_key(base_url, app_id, api_key)
        pacer_key = make_rate_pacer_key(self.provider_name, base_url, f"{app_id or ''}|{api_key}")
        is_auto_slot, candidates = self._build_candidate_slots(cache_key)

        ctx = _coerce_context(context, env=self.env)
        corpus_json = _build_doubao_corpus_context(ctx)
        b64_wav = base64.b64encode(wav_bytes).decode("ascii")

        req_block: dict[str, Any] = {
            "model_name": model or "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
            "enable_ddc": True,
        }
        if corpus_json is not None:
            req_block["corpus"] = {"context": corpus_json}

        payload = {
            "user": {"uid": "agent-voice-input"},
            "audio": {
                "data": b64_wav,
                "format": "wav",
                "rate": 16000,
                "bits": 16,
                "channel": 1,
            },
            "request": req_block,
        }
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        auth_hdrs = self._auth_headers(app_id, api_key)

        eff_timeout = float(self.cfg.asr.timeout_sec)
        t0, eff_deadline = self._resolve_deadline(
            eff_timeout, deadline, stage="transcribe", extra_secrets=secrets
        )
        slot_errors: list[str] = []
        retries_box = [0]
        retry_reasons_box: list[str] = []

        try:
            for mode, rid in candidates:
                self._checkpoint_cancel(cancel_token, eff_cancelled)
                try:
                    if mode == "flash":
                        text = self._run_flash(
                            base_url,
                            auth_hdrs,
                            rid,
                            body_bytes,
                            eff_deadline,
                            secrets,
                            budget_sec=eff_timeout,
                            pacer_key=pacer_key,
                            retries_box=retries_box,
                            retry_reasons_box=retry_reasons_box,
                            is_cancelled=eff_cancelled,
                            cancel_token=cancel_token,
                        )
                    else:
                        text = self._run_submit_and_query(
                            base_url,
                            auth_hdrs,
                            rid,
                            body_bytes,
                            t0,
                            eff_deadline,
                            secrets,
                            budget_sec=eff_timeout,
                            pacer_key=pacer_key,
                            retries_box=retries_box,
                            retry_reasons_box=retry_reasons_box,
                            is_cancelled=eff_cancelled,
                            cancel_token=cancel_token,
                        )
                    self._checkpoint_cancel(cancel_token, eff_cancelled)
                    if is_auto_slot:
                        with _DOUBAO_SLOT_LOCK:
                            _DOUBAO_SLOT_CACHE[cache_key] = (mode, rid)
                    latency_ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
                    return AsrResult(
                        text=strip_lenticular_artifacts(text).strip(),
                        provider=self.provider_name,
                        model=model,
                        latency_ms=latency_ms,
                        is_single_hop_refined=False,
                        retries=retries_box[0],
                        retry_reasons=cap_asr_retry_reasons(retry_reasons_box),
                    )
                except _DoubaoSlotUnavailableError as slot_exc:
                    with _DOUBAO_SLOT_LOCK:
                        if _DOUBAO_SLOT_CACHE.get(cache_key) == (mode, rid):
                            _DOUBAO_SLOT_CACHE.pop(cache_key, None)
                    slot_errors.append(f"{rid}({mode}): {slot_exc.status_code}")
                    continue
        except OperationCancelled as cancel_exc:
            if retries_box[0] > 0:
                cancel_exc.retries_used = max(
                    retries_box[0],
                    int(getattr(cancel_exc, "retries_used", 0) or 0),
                )
            if retry_reasons_box:
                cancel_exc.retry_reasons = cap_asr_retry_reasons(
                    [*getattr(cancel_exc, "retry_reasons", ()), *retry_reasons_box]
                )
            raise

        raise self._fail(
            "Doubao ASR: no granted/allowed resource slot available: " + "; ".join(slot_errors),
            extra_secrets=secrets,
            retries_used=retries_box[0],
            retry_reasons=retry_reasons_box,
        )

    def probe_ping(self, *, timeout_sec: float = 30.0) -> tuple[str, int, str]:
        """Lightweight online connectivity, auth, and slot probe for Doubao BigModel ASR (1.0/2.0)."""
        t0 = self.clock_fn()
        budget = max(0.5, float(timeout_sec))
        deadline = t0 + budget
        secrets: tuple[str, ...] = ()
        try:
            app_id, api_key, secrets = self._resolve_auth()
            base_url = _resolve_doubao_base_url(self.cfg.asr.base_url)
            cache_key = self._make_cache_key(base_url, app_id, api_key)
            _, candidates = self._build_candidate_slots(cache_key)
            auth_hdrs = self._auth_headers(app_id, api_key)
            silent_wav = pack_pcm16_mono_wav([0] * 1600, sample_rate=16000)
            payload = {
                "user": {"uid": "agent-voice-input"},
                "audio": {
                    "data": base64.b64encode(silent_wav).decode("ascii"),
                    "format": "wav",
                    "rate": 16000,
                    "bits": 16,
                    "channel": 1,
                },
                "request": {
                    "model_name": self.cfg.asr.effective_model("doubao") or "bigmodel",
                },
            }
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            slot_errors: list[str] = []
            for mode, rid in candidates:
                rem = deadline - self.clock_fn()
                if rem <= 0.05:
                    ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
                    return "FAIL", ms, f"FAIL ({ms}ms: Doubao ping exceeded {budget:.1f}s deadline)"
                endpoint = f"{base_url}/recognize/flash" if mode == "flash" else f"{base_url}/submit"
                headers = {
                    **auth_hdrs,
                    "Content-Type": "application/json",
                    "X-Api-Resource-Id": rid,
                    "X-Api-Request-Id": str(uuid.uuid4()),
                    "X-Api-Sequence": "-1",
                }
                resp = self.transport(
                    HttpRequest(
                        url=endpoint,
                        method="POST",
                        headers=headers,
                        body=body_bytes,
                        timeout_sec=rem,
                        connect_timeout_sec=rem,
                    )
                )
                ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                api_code, api_msg = self._extract_doubao_status(resp, data, secrets)
                if 200 <= resp.status < 300:
                    is_ok = api_code in ("20000000", "20000003") or (
                        mode == "flash"
                        and not api_code
                        and isinstance(data, Mapping)
                        and "result" in data
                    )
                    if is_ok:
                        return "OK", ms, f"OK ({ms}ms, slot={rid}/{mode})"
                if self._is_recoverable_slot_error(resp.status, api_code, api_msg):
                    slot_errors.append(f"{rid}({mode}): {_bounded_slot_status_code(api_code, resp.status)}")
                    continue
                if resp.status in (401, 403):
                    auth_hint = (
                        "DOUBAO_ASR_APP_ID / DOUBAO_ASR_API_KEY"
                        if app_id
                        else "DOUBAO_SPEECH_API_KEY"
                    )
                    return (
                        "FAIL",
                        ms,
                        f"FAIL (HTTP {resp.status} unauthorized, {ms}ms; check {auth_hint})",
                    )
                detail = api_msg or "unexpected status"
                return (
                    "FAIL",
                    ms,
                    f"FAIL (HTTP {resp.status} code={api_code or '-'}, {ms}ms: {detail[:140]})",
                )
            ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
            return (
                "FAIL",
                ms,
                f"FAIL ({ms}ms: no granted Doubao ASR slot; tried {', '.join(slot_errors)})",
            )
        except Exception as exc:
            ms = max(0, int(round((self.clock_fn() - t0) * 1000)))
            safe = self._safe_excerpt(str(exc), secrets, limit=160)
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"

    def _extract_doubao_status(
        self, resp: HttpResponse, data: Mapping[str, Any], secrets: Sequence[str]
    ) -> tuple[str, str]:
        api_code = _header_ci(resp.headers, "x-api-status-code")
        api_msg = _header_ci(resp.headers, "x-api-message")
        header_obj = data.get("header") if isinstance(data.get("header"), dict) else {}
        if not api_code:
            api_code = str(header_obj.get("code") or data.get("code") or "").strip()
        if not api_msg:
            raw_msg = str(header_obj.get("message") or data.get("message") or resp.text()).strip()
            api_msg = self._safe_excerpt(raw_msg, secrets, limit=200)
        else:
            api_msg = self._safe_excerpt(api_msg, secrets, limit=200)
        return api_code, api_msg

    @staticmethod
    def _is_recoverable_slot_error(http_status: int, api_code: str, api_msg: str) -> bool:
        if api_code == "45000030":
            return True
        low = api_msg.lower()
        if api_code == "45000000" and (
            not low
            or "resource" in low
            or "not allowed" in low
            or "not granted" in low
            or "permission" in low
        ):
            return True
        if http_status == 403 and ("not granted" in low or "resource" in low):
            return True
        if http_status == 400 and "resourceid" in low and "not allowed" in low:
            return True
        return False

    def _run_flash(
        self,
        base_url: str,
        auth_hdrs: Mapping[str, str],
        rid: str,
        body_bytes: bytes,
        deadline: float,
        secrets: Sequence[str],
        *,
        budget_sec: float | None = None,
        pacer_key: str = "",
        retries_box: list[int] | None = None,
        retry_reasons_box: list[str] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> str:
        max_retries = max(0, int(self.cfg.asr.max_retries))
        rbox = retries_box if retries_box is not None else [0]
        reasons = retry_reasons_box if retry_reasons_box is not None else []
        retry_pending = False
        pending_err: AsrError | None = None
        while True:
            self._checkpoint_cancel(cancel_token, is_cancelled)
            try:
                rem = self._remaining_timeout(deadline, rid, "flash", secrets, budget_sec=budget_sec)
                req_id = str(uuid.uuid4())
                headers = {
                    **auth_hdrs,
                    "Content-Type": "application/json",
                    "X-Api-Resource-Id": rid,
                    "X-Api-Request-Id": req_id,
                    "X-Api-Sequence": "-1",
                }
                resp = self._send(
                    HttpRequest(
                        url=f"{base_url}/recognize/flash",
                        method="POST",
                        headers=headers,
                        body=body_bytes,
                        timeout_sec=rem,
                        cancel_token=cancel_token,
                    ),
                    extra_secrets=secrets,
                    deadline=deadline,
                    pacer_key=pacer_key,
                    is_cancelled=is_cancelled,
                    cancel_token=cancel_token,
                )
                if retry_pending:
                    rbox[0] += 1
                    if pending_err is not None:
                        append_asr_retry_reason(reasons, pending_err)
                    retry_pending = False
                    pending_err = None
                non_json = False
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                    non_json = bool(resp.body.strip())
                api_code, api_msg = self._extract_doubao_status(resp, data, secrets)
                if api_code == "20000003":
                    return ""
                if (
                    resp.status == 200
                    and not non_json
                    and (api_code == "20000000" or (not api_code and "result" in data))
                ):
                    res = data.get("result")
                    return str(res.get("text") or "").strip() if isinstance(res, dict) else ""
                is_rl, _ = _is_doubao_rate_limit(resp.status, api_code, api_msg)
                if not is_rl and self._is_recoverable_slot_error(resp.status, api_code, api_msg):
                    raise _DoubaoSlotUnavailableError(
                        _bounded_slot_status_code(api_code, resp.status)
                    )
                cat = classify_http_error_category(
                    resp.status,
                    non_json=non_json and not api_code,
                    error_code=api_code,
                    error_message=api_msg,
                    retry_kind="rate_limit" if is_rl else "",
                )
                code_sfx = f" code={api_code}" if api_code.isdigit() else ""
                raise self._fail_http(
                    f"{format_http_error_summary(resp.status, cat, prefix=f'Doubao flash ({rid}) failed')}{code_sfx}",
                    resp,
                    data,
                    extra_secrets=secrets,
                    provider="doubao",
                    non_json=non_json and not api_code,
                    api_code=api_code,
                    api_msg=api_msg,
                )
            except AsrError as err:
                if retry_pending and err.request_sent:
                    rbox[0] += 1
                    if pending_err is not None:
                        append_asr_retry_reason(reasons, pending_err)
                retry_pending = False
                pending_err = None
                self._checkpoint_cancel(cancel_token, is_cancelled)
                if not err.request_sent or not self._maybe_backoff_before_retry(
                    err,
                    retries_used=rbox[0],
                    max_retries=max_retries,
                    deadline=deadline,
                    pacer_key=pacer_key,
                    is_cancelled=is_cancelled,
                    cancel_token=cancel_token,
                ):
                    self._checkpoint_cancel(cancel_token, is_cancelled)
                    err.retries_used = rbox[0]
                    err.retry_reasons = cap_asr_retry_reasons(reasons)
                    raise
                retry_pending = True
                pending_err = err

    def _run_submit_and_query(
        self,
        base_url: str,
        auth_hdrs: Mapping[str, str],
        rid: str,
        body_bytes: bytes,
        t0: float,
        deadline: float,
        secrets: Sequence[str],
        *,
        budget_sec: float | None = None,
        pacer_key: str = "",
        retries_box: list[int] | None = None,
        retry_reasons_box: list[str] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> str:
        max_retries = max(0, int(self.cfg.asr.max_retries))
        rbox = retries_box if retries_box is not None else [0]
        reasons = retry_reasons_box if retry_reasons_box is not None else []
        common_headers: dict[str, str] = {}

        # Phase 1: submit task (retries on rate_limit / transient errors)
        retry_pending = False
        pending_err: AsrError | None = None
        while True:
            self._checkpoint_cancel(cancel_token, is_cancelled)
            try:
                rem = self._remaining_timeout(deadline, rid, "submit", secrets, budget_sec=budget_sec)
                req_id = str(uuid.uuid4())
                common_headers = {
                    **auth_hdrs,
                    "Content-Type": "application/json",
                    "X-Api-Resource-Id": rid,
                    "X-Api-Request-Id": req_id,
                    "X-Api-Sequence": "-1",
                }
                submit_resp = self._send(
                    HttpRequest(
                        url=f"{base_url}/submit",
                        method="POST",
                        headers=common_headers,
                        body=body_bytes,
                        timeout_sec=rem,
                        cancel_token=cancel_token,
                    ),
                    extra_secrets=secrets,
                    deadline=deadline,
                    pacer_key=pacer_key,
                    is_cancelled=is_cancelled,
                    cancel_token=cancel_token,
                )
                if retry_pending:
                    rbox[0] += 1
                    if pending_err is not None:
                        append_asr_retry_reason(reasons, pending_err)
                    retry_pending = False
                    pending_err = None
                sub_non_json = False
                try:
                    submit_data = submit_resp.json()
                except ValueError:
                    submit_data = {}
                    sub_non_json = bool(submit_resp.body.strip())
                sub_code, sub_msg = self._extract_doubao_status(submit_resp, submit_data, secrets)
                if sub_code == "20000003":
                    return ""
                if submit_resp.status == 200 and sub_code == "20000000":
                    break
                is_rl, _ = _is_doubao_rate_limit(submit_resp.status, sub_code, sub_msg)
                if not is_rl and self._is_recoverable_slot_error(
                    submit_resp.status, sub_code, sub_msg
                ):
                    raise _DoubaoSlotUnavailableError(
                        _bounded_slot_status_code(sub_code, submit_resp.status)
                    )
                cat = classify_http_error_category(
                    submit_resp.status,
                    non_json=sub_non_json and not sub_code,
                    error_code=sub_code,
                    error_message=sub_msg,
                    retry_kind="rate_limit" if is_rl else "",
                )
                code_sfx = f" code={sub_code}" if sub_code.isdigit() else ""
                raise self._fail_http(
                    f"{format_http_error_summary(submit_resp.status, cat, prefix=f'Doubao submit ({rid}) failed')}{code_sfx}",
                    submit_resp,
                    submit_data,
                    extra_secrets=secrets,
                    provider="doubao",
                    non_json=sub_non_json and not sub_code,
                    api_code=sub_code,
                    api_msg=sub_msg,
                )
            except AsrError as err:
                if retry_pending and err.request_sent:
                    rbox[0] += 1
                    if pending_err is not None:
                        append_asr_retry_reason(reasons, pending_err)
                retry_pending = False
                pending_err = None
                self._checkpoint_cancel(cancel_token, is_cancelled)
                if not err.request_sent or not self._maybe_backoff_before_retry(
                    err,
                    retries_used=rbox[0],
                    max_retries=max_retries,
                    deadline=deadline,
                    pacer_key=pacer_key,
                    is_cancelled=is_cancelled,
                    cancel_token=cancel_token,
                ):
                    self._checkpoint_cancel(cancel_token, is_cancelled)
                    err.retries_used = rbox[0]
                    err.retry_reasons = cap_asr_retry_reasons(reasons)
                    raise
                retry_pending = True
                pending_err = err

        # Phase 2: poll /query reusing the exact same X-Api-Request-Id under unified deadline
        query_body = b"{}"
        wait_sec = _doubao_poll_wait_sec(0.0)
        poll_t0 = self.clock_fn()
        need_poll_sleep = True
        retry_pending = False
        pending_err = None

        while True:
            self._checkpoint_cancel(cancel_token, is_cancelled)
            try:
                if need_poll_sleep:
                    rem_before_sleep = self._remaining_timeout(
                        deadline, rid, "query", secrets, budget_sec=budget_sec
                    )
                    _sleep_cooperative(
                        min(wait_sec, rem_before_sleep),
                        sleep_fn=self.sleep_fn,
                        is_cancelled=is_cancelled,
                        cancel_token=cancel_token,
                    )
                    self._checkpoint_cancel(cancel_token, is_cancelled)
                need_poll_sleep = True
                rem_for_query = self._remaining_timeout(
                    deadline, rid, "query", secrets, budget_sec=budget_sec
                )

                q_resp = self._send(
                    HttpRequest(
                        url=f"{base_url}/query",
                        method="POST",
                        headers=common_headers,
                        body=query_body,
                        timeout_sec=rem_for_query,
                        cancel_token=cancel_token,
                    ),
                    extra_secrets=secrets,
                    deadline=deadline,
                    pacer_key=pacer_key,
                    is_cancelled=is_cancelled,
                    cancel_token=cancel_token,
                )
                if retry_pending:
                    rbox[0] += 1
                    if pending_err is not None:
                        append_asr_retry_reason(reasons, pending_err)
                    retry_pending = False
                    pending_err = None
                q_non_json = False
                try:
                    q_data = q_resp.json()
                except ValueError:
                    q_data = {}
                    q_non_json = bool(q_resp.body.strip())
                q_code, q_msg = self._extract_doubao_status(q_resp, q_data, secrets)
                if q_code == "20000000" and q_resp.status == 200 and not q_non_json:
                    res = q_data.get("result")
                    return str(res.get("text") or "").strip() if isinstance(res, dict) else ""
                if q_code == "20000003":
                    return ""
                if q_code in ("20000001", "20000002"):
                    total_elapsed = self.clock_fn() - t0
                    poll_elapsed = self.clock_fn() - poll_t0
                    if self.clock_fn() >= deadline:
                        raise self._fail(
                            f"Doubao query ({rid}) timed out after {total_elapsed:.2f}s (last code={q_code})",
                            extra_secrets=secrets,
                            retry_kind="transient",
                        )
                    wait_sec = _doubao_poll_wait_sec(poll_elapsed)
                    continue
                q_rl, _ = _is_doubao_rate_limit(q_resp.status, q_code, q_msg)
                cat = classify_http_error_category(
                    q_resp.status,
                    non_json=q_non_json and not q_code,
                    error_code=q_code,
                    error_message=q_msg,
                    retry_kind="rate_limit" if q_rl else "",
                )
                code_sfx = f" code={q_code}" if q_code.isdigit() else ""
                raise self._fail_http(
                    f"{format_http_error_summary(q_resp.status, cat, prefix=f'Doubao query ({rid}) failed')}{code_sfx}",
                    q_resp,
                    q_data,
                    extra_secrets=secrets,
                    provider="doubao",
                    non_json=q_non_json and not q_code,
                    api_code=q_code,
                    api_msg=q_msg,
                )
            except AsrError as err:
                if retry_pending and err.request_sent:
                    rbox[0] += 1
                    if pending_err is not None:
                        append_asr_retry_reason(reasons, pending_err)
                retry_pending = False
                pending_err = None
                self._checkpoint_cancel(cancel_token, is_cancelled)
                if not err.request_sent or not self._maybe_backoff_before_retry(
                    err,
                    retries_used=rbox[0],
                    max_retries=max_retries,
                    deadline=deadline,
                    pacer_key=pacer_key,
                    is_cancelled=is_cancelled,
                    cancel_token=cancel_token,
                ):
                    self._checkpoint_cancel(cancel_token, is_cancelled)
                    err.retries_used = rbox[0]
                    err.retry_reasons = cap_asr_retry_reasons(reasons)
                    raise
                retry_pending = True
                pending_err = err
                need_poll_sleep = False

