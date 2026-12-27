"""Stage 1/2 ASR hotwords quota specs, provider budgeting, projection, and vocabulary hint formatting."""
from __future__ import annotations

from dataclasses import dataclass, replace
import html
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
import unicodedata

from .config import (
    ASR_PROVIDER_ALIASES,
    DEFAULT_ASR_MODELS,
    is_dashscope_omni_chat_model,
    is_gemini_native_url,
    resolve_asr_api,
)
from .hotwords import (
    AmbiguousAlias,
    HotwordEntry,
    HotwordsTable,
    MAX_HOTWORD_ALIASES,
    MIN_HOTWORD_ALIAS_CHARS,
    _CTRL_CHAR_RE,
    _UNICODE_LINE_SEPS,
    _XML_BRACKET_RE,
    dedupe_hotwords_ci,
    load_hotwords_table,
    normalize_hotword_key,
    order_stage2_entries,
)

STAGE2_HOTWORDS_MAX_ITEMS: int = 350
STAGE2_HOTWORDS_MAX_CHARS: int = 3000
SINGLE_HOP_HOTWORDS_MAX_ITEMS: int = STAGE2_HOTWORDS_MAX_ITEMS
SINGLE_HOP_HOTWORDS_MAX_CHARS: int = STAGE2_HOTWORDS_MAX_CHARS
STAGE2_VOCABULARY_HINTS_PREAMBLE: str = (
    "Speaker's personal names/terms. Use ONLY to fix a draft word that sounds like an entry "
    "AND clearly means it in context; otherwise ignore. Entries under 'ASR has misheard as:' "
    "are known examples, not exhaustive—still map other close-sounding mishearings to the "
    "listed canonical term when context clearly refers to it. Never insert unspoken terms, "
    "never translate a correctly recognized native word (豆包 stays 豆包, unless explicitly "
    "listed under 'ASR has misheard as:'), never mention this list."
)

_OPENAI_KEYWORD_FORBIDDEN_RE = _XML_BRACKET_RE

# Verified OpenRouter /audio/transcriptions models that accept top-level keyterms[]
# (protocol-verified against upstream endpoints).
# Note: deepgram/nova-3 returns HTTP 400 on OpenRouter top-level keyterms and is intentionally excluded;
# unverified models (e.g. mistralai/voxtral-mini-3b-2507) are excluded until protocol-verified.
_OPENROUTER_KEYTERMS_MODELS: frozenset[str] = frozenset(
    {
        "microsoft/mai-transcribe-2.5",
        "microsoft/mai-transcribe-2",
        "openai/gpt-transcribe",
        "x-ai/grok-stt-2.0",
        "mistralai/voxtral-small-transcribe-3-0",
        "elevenlabs/scribe-v2",
        "google/gemini-3.5-transcribe",
        "assemblyai/universal-3-6-pro",
    }
)

# Per-model keyterms term-count overrides for OpenRouter STT models verified with higher capacity.
# microsoft/mai-transcribe-2.5 (Azure Speech PhraseList) is live-verified up to 1,000 terms with zero
# recitation/hallucination while other verified OpenRouter models retain the conservative 50-term cap.
_OPENROUTER_KEYTERMS_MODEL_MAX_TERMS: dict[str, int] = {
    "microsoft/mai-transcribe-2.5": 1000,
}


@dataclass(frozen=True)
class HotwordsQuotaSpec:
    key: str
    label: str
    max_terms: int
    max_chars: int | None
    separator: str = ""
    max_term_chars: int | None = None
    collapse_file_ext: bool = False
    sanitize_openai_keywords: bool = False
    note: str = ""


@dataclass(frozen=True)
class HotwordsBudgetResult:
    provider: str
    spec_key: str
    label: str
    kept: tuple[str, ...]
    dropped: tuple[str, ...]
    total_input: int
    used_chars: int
    max_terms: int
    max_chars: int | None
    note: str = ""
    personal_kept: int = 0
    dynamic_kept: int = 0
    builtin_kept: int = 0
    personal_dropped: int = 0

    @property
    def kept_count(self) -> int:
        return len(self.kept)

    @property
    def dropped_count(self) -> int:
        return len(self.dropped)

    @property
    def truncated(self) -> bool:
        return bool(self.dropped)

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "spec_key": self.spec_key,
            "label": self.label,
            "kept_count": self.kept_count,
            "dropped_count": self.dropped_count,
            "dropped": list(self.dropped),
            "total_input": self.total_input,
            "used_chars": self.used_chars,
            "max_terms": self.max_terms,
            "max_chars": self.max_chars,
            "truncated": self.truncated,
            "note": self.note,
            "personal_kept": self.personal_kept,
            "dynamic_kept": self.dynamic_kept,
            "builtin_kept": self.builtin_kept,
            "personal_dropped": self.personal_dropped,
        }


@dataclass(frozen=True)
class Stage2HotwordsBudgetSummary:
    kept_count: int
    dropped_count: int
    total_input: int
    used_chars: int
    max_items: int
    max_chars: int
    dropped: tuple[str, ...] = ()
    warnings_count: int = 0
    mode: str = "personal"
    scopes: tuple[str, ...] = ()

    @property
    def truncated(self) -> bool:
        return self.dropped_count > 0

    def as_safe_counts_dict(self) -> dict[str, int]:
        """Return privacy-safe integer counters only (never includes term text)."""
        return {
            "total": self.total_input,
            "kept": self.kept_count,
            "dropped_count": self.dropped_count,
            "used_chars": self.used_chars,
            "max_items": self.max_items,
            "max_chars": self.max_chars,
            "warnings_count": self.warnings_count,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "scopes": list(self.scopes),
            "kept_count": self.kept_count,
            "dropped_count": self.dropped_count,
            "dropped": list(self.dropped),
            "total_input": self.total_input,
            "used_chars": self.used_chars,
            "max_items": self.max_items,
            "max_chars": self.max_chars,
            "warnings_count": self.warnings_count,
            "truncated": self.truncated,
        }


# Single source of truth for per-provider ASR hotword quotas (aligned with
# per-provider protocol measurements):
# - Doubao file API contract supports up to 5,000 terms; recall is sharpest around 30-50 terms.
# - DashScope qwen3-asr-flash hard cap is 10,000 text_tokens (~14,500 chars); conservatively held at
#   150 terms / 1,800 chars with "\n"-separated isolation (plus post-ASR recitation rescue) because
#   250 enumeration-joined terms triggered verbatim recitation hallucination in live audio
#   (Stage 2's 350 items + aliases already cover the tail; revisit cap expansion after live stability).
# - OpenAI gpt-transcribe supports native keywords[] (50 terms sweet spot; must strip <, >, \r, \n).
# - Whisper /audio/transcriptions reserves 7 chars for "常用技术术语：" (360 - 7 = 353).
# - Single-hop multimodal models align with Stage 2 wide vocabulary hints (350 items / 3,000 chars).
HOTWORDS_QUOTA_SPECS: dict[str, HotwordsQuotaSpec] = {
    "doubao": HotwordsQuotaSpec(
        key="doubao",
        label="doubao",
        max_terms=50,
        max_chars=1000,
        separator="",
        max_term_chars=60,
        collapse_file_ext=True,
    ),
    "openai_keywords": HotwordsQuotaSpec(
        key="openai_keywords",
        label="openai(keywords)",
        max_terms=50,
        max_chars=None,
        separator="",
        sanitize_openai_keywords=True,
    ),
    "whisper": HotwordsQuotaSpec(
        key="whisper",
        label="whisper",
        max_terms=35,
        max_chars=353,
        separator="、",
    ),
    "dashscope": HotwordsQuotaSpec(
        key="dashscope",
        label="dashscope",
        max_terms=150,
        max_chars=1800,
        separator="\n",
    ),
    "single_hop": HotwordsQuotaSpec(
        key="single_hop",
        label="single_hop",
        max_terms=SINGLE_HOP_HOTWORDS_MAX_ITEMS,
        max_chars=SINGLE_HOP_HOTWORDS_MAX_CHARS,
        separator=", ",
    ),
    "openrouter_keyterms": HotwordsQuotaSpec(
        key="openrouter_keyterms",
        label="openrouter(keyterms)",
        max_terms=50,
        max_chars=None,
        separator="",
        max_term_chars=100,
    ),
    "openrouter_stt_unsupported": HotwordsQuotaSpec(
        key="openrouter_stt_unsupported",
        label="openrouter(stt)",
        max_terms=0,
        max_chars=0,
        separator="",
        note=(
            "OpenRouter /audio/transcriptions keyterms is only enabled for verified models "
            "(mai-transcribe, gpt-transcribe, grok-stt, voxtral, scribe, gemini-transcribe, assemblyai); "
            "use single-hop or Stage 2 refiner"
        ),
    ),
    "deepseek_asr_unsupported": HotwordsQuotaSpec(
        key="deepseek_asr_unsupported",
        label="deepseek(asr)",
        max_terms=0,
        max_chars=0,
        separator="",
        note="DeepSeek /tools/asr does not accept hotwords/prompt fields; rely on Stage 2 refiner",
    ),
}

MAINSTREAM_QUOTA_PROVIDERS: tuple[str, ...] = ("doubao", "dashscope", "openai", "whisper", "gemini")


def sanitize_openai_keyword(word: str) -> str:
    """Strip characters rejected by OpenAI ``keywords[]`` (``<``, ``>``, ``\\r``, ``\\n``, control chars)."""
    if not isinstance(word, str):
        return ""
    s = _OPENAI_KEYWORD_FORBIDDEN_RE.sub("", word)
    s = _CTRL_CHAR_RE.sub(" ", s)
    for ch in _UNICODE_LINE_SEPS:
        if ch in s:
            s = s.replace(ch, " ")
    return " ".join(s.split())


def resolve_hotwords_quota_spec(
    provider: str,
    *,
    model: str = "",
    api: str = "",
    base_url: str = "",
) -> HotwordsQuotaSpec:
    """Resolve the exact hotwords quota specification for an ASR provider/model/protocol route."""
    raw = (provider or "").strip().lower()
    prov = ASR_PROVIDER_ALIASES.get(raw, raw)

    if prov == "doubao":
        return HOTWORDS_QUOTA_SPECS["doubao"]
    if prov == "deepseek":
        return HOTWORDS_QUOTA_SPECS["deepseek_asr_unsupported"]
    if prov in ("whisper", "stt", "audio-transcriptions"):
        return HOTWORDS_QUOTA_SPECS["whisper"]
    if prov in ("single_hop", "single-hop", "chat-completions"):
        return HOTWORDS_QUOTA_SPECS["single_hop"]
    if prov == "gemini":
        if (
            base_url.strip()
            and not is_gemini_native_url(base_url)
            and (api or "").strip().lower() == "audio-transcriptions"
        ):
            return HOTWORDS_QUOTA_SPECS["whisper"]
        return HOTWORDS_QUOTA_SPECS["single_hop"]
    if prov == "dashscope":
        eff_model = model.strip() or DEFAULT_ASR_MODELS["dashscope"]
        if is_dashscope_omni_chat_model(eff_model, base_url):
            return HOTWORDS_QUOTA_SPECS["single_hop"]
        return HOTWORDS_QUOTA_SPECS["dashscope"]
    if prov == "openrouter":
        eff_model = model.strip() or DEFAULT_ASR_MODELS["openrouter"]
        eff_api = resolve_asr_api("openrouter", eff_model, api or "auto", base_url)
        if eff_api == "chat-completions":
            return HOTWORDS_QUOTA_SPECS["single_hop"]
        base_model = eff_model.lower().split(":", 1)[0]
        if base_model in _OPENROUTER_KEYTERMS_MODELS:
            base_spec = HOTWORDS_QUOTA_SPECS["openrouter_keyterms"]
            override_max = _OPENROUTER_KEYTERMS_MODEL_MAX_TERMS.get(base_model)
            if override_max is not None:
                return replace(base_spec, max_terms=override_max)
            return base_spec
        return HOTWORDS_QUOTA_SPECS["openrouter_stt_unsupported"]
    if prov == "openai":
        eff_model = model.strip() or DEFAULT_ASR_MODELS["openai"]
        eff_api = resolve_asr_api("openai", eff_model, api or "auto", base_url)
        if eff_api == "chat-completions":
            return HOTWORDS_QUOTA_SPECS["single_hop"]
        low_model = eff_model.lower()
        if "whisper" in low_model or low_model.startswith("gpt-4o-"):
            return HOTWORDS_QUOTA_SPECS["whisper"]
        return HOTWORDS_QUOTA_SPECS["openai_keywords"]
    if prov in ("groq", "siliconflow", "openai-compatible"):
        eff_model = model.strip() or DEFAULT_ASR_MODELS.get(prov, "")
        eff_api = resolve_asr_api(prov, eff_model, api or "auto", base_url)
        if eff_api == "chat-completions":
            return HOTWORDS_QUOTA_SPECS["single_hop"]
        return HOTWORDS_QUOTA_SPECS["whisper"]
    return HOTWORDS_QUOTA_SPECS["single_hop"]


def _normalize_stage1_candidate(
    raw_w: str,
    spec: HotwordsQuotaSpec,
    canonical_by_low: Mapping[str, str],
) -> str | None:
    """Normalize a single Stage 1 candidate (OpenAI sanitization + Doubao file-extension stem collapse)."""
    w = raw_w
    if spec.sanitize_openai_keywords:
        w = sanitize_openai_keyword(w)
        if not w:
            return None
    if spec.collapse_file_ext and "." in w:
        stem, ext = w.rsplit(".", 1)
        if len(stem) >= 3 and ext.isalnum() and (stem_low := normalize_hotword_key(stem)) in canonical_by_low:
            w = canonical_by_low[stem_low]
    return w


def budget_hotwords_for_provider(
    terms: Sequence[str],
    provider: str,
    *,
    model: str = "",
    api: str = "",
    base_url: str = "",
    max_terms: int | None = None,
    max_chars: int | None = None,
) -> HotwordsBudgetResult:
    """Select priority-ordered (head-first) whole hotwords within ``provider``'s exact term & char quota."""
    spec = resolve_hotwords_quota_spec(provider, model=model, api=api, base_url=base_url)
    eff_max_terms = spec.max_terms if max_terms is None else max(0, int(max_terms))
    eff_max_chars = spec.max_chars if max_chars is None else max(0, int(max_chars))
    cleaned_words = dedupe_hotwords_ci(terms)

    canonical_by_low: dict[str, str] = {}
    if spec.collapse_file_ext:
        for w in cleaned_words:
            canonical_by_low.setdefault(normalize_hotword_key(w), w)

    kept: list[str] = []
    dropped: list[str] = []
    used_chars = 0
    seen_out_low: set[str] = set()
    sep_len = len(spec.separator)

    for raw_w in cleaned_words:
        w = _normalize_stage1_candidate(raw_w, spec, canonical_by_low)
        if w is None:
            dropped.append(raw_w)
            continue
        w_low = normalize_hotword_key(w)
        if w_low in seen_out_low:
            continue
        seen_out_low.add(w_low)

        if eff_max_terms <= 0 or len(kept) >= eff_max_terms:
            dropped.append(w)
            continue

        if spec.max_term_chars is not None and len(w) > spec.max_term_chars:
            dropped.append(w)
            continue

        add_len = len(w) + (sep_len if kept else 0)
        if eff_max_chars is not None and (eff_max_chars <= 0 or used_chars + add_len > eff_max_chars):
            dropped.append(w)
            continue

        kept.append(w)
        used_chars += add_len

    disp_provider = (provider or spec.label).strip().lower() or spec.label
    return HotwordsBudgetResult(
        provider=disp_provider,
        spec_key=spec.key,
        label=spec.label,
        kept=tuple(kept),
        dropped=tuple(dropped),
        total_input=len(kept) + len(dropped),
        used_chars=used_chars,
        max_terms=eff_max_terms,
        max_chars=eff_max_chars,
        note=spec.note,
    )


def project_stage1_hotwords(
    ctx: Any,
    provider: str,
    *,
    model: str = "",
    api: str = "",
    base_url: str = "",
    max_terms: int | None = None,
    max_chars: int | None = None,
) -> HotwordsBudgetResult:
    """Project three-bucket ``AsrContext`` hotwords for Stage 1 ASR with dynamic reserve & overflow backfill.

    When ``ctx.hotwords_bucketed`` is False, falls back to flat ``budget_hotwords_for_provider(ctx.hotwords, ...)``.
    When True:
    - ``mode == "general"``: 100% of quota goes to ``personal_hotwords`` (``dynamic`` and ``builtin`` excluded).
    - ``mode == "agent"``: reserves ``ceil(30%)`` terms for ``dynamic_hotwords`` (0 if ``eff_max_terms < 3``)
      and caps Pass 1 personal chars at 70%, then backfills remaining slots/chars via
      ``personal_overflow -> dynamic_overflow -> builtin``.
    All three passes share one sanitizer, one Doubao stem index, one global ``seen`` set, and one budget counter.
    """
    if not bool(getattr(ctx, "hotwords_bucketed", False)):
        return budget_hotwords_for_provider(
            getattr(ctx, "hotwords", ()),
            provider,
            model=model,
            api=api,
            base_url=base_url,
            max_terms=max_terms,
            max_chars=max_chars,
        )

    spec = resolve_hotwords_quota_spec(provider, model=model, api=api, base_url=base_url)
    eff_max_terms = spec.max_terms if max_terms is None else max(0, int(max_terms))
    eff_max_chars = spec.max_chars if max_chars is None else max(0, int(max_chars))
    disp_provider = (provider or spec.label).strip().lower() or spec.label
    mode = (str(getattr(ctx, "mode", "agent") or "agent")).strip().lower()

    p_clean = dedupe_hotwords_ci(getattr(ctx, "personal_hotwords", ()) or ())
    if mode == "general":
        flat = budget_hotwords_for_provider(
            p_clean,
            provider,
            model=model,
            api=api,
            base_url=base_url,
            max_terms=max_terms,
            max_chars=max_chars,
        )
        return HotwordsBudgetResult(
            provider=flat.provider,
            spec_key=flat.spec_key,
            label=flat.label,
            kept=flat.kept,
            dropped=flat.dropped,
            total_input=flat.total_input,
            used_chars=flat.used_chars,
            max_terms=flat.max_terms,
            max_chars=flat.max_chars,
            note=flat.note,
            personal_kept=flat.kept_count,
            dynamic_kept=0,
            builtin_kept=0,
            personal_dropped=flat.dropped_count,
        )

    d_clean = dedupe_hotwords_ci(getattr(ctx, "dynamic_hotwords", ()) or ())
    b_clean = dedupe_hotwords_ci(getattr(ctx, "builtin_hotwords", ()) or ())

    # Single shared Doubao stem-collapse table across all active buckets in priority order
    canonical_by_low: dict[str, str] = {}
    if spec.collapse_file_ext:
        for w in (*p_clean, *d_clean, *b_clean):
            canonical_by_low.setdefault(normalize_hotword_key(w), w)

    dyn_reserve = 0 if eff_max_terms < 3 else (eff_max_terms * 3 + 9) // 10
    p_term_cap = max(0, eff_max_terms - dyn_reserve)
    p_char_cap = int(eff_max_chars * 0.70) if eff_max_chars is not None else None

    kept: list[str] = []
    dropped: list[str] = []
    used_chars = 0
    seen_out_low: set[str] = set()
    sep_len = len(spec.separator)
    personal_kept = 0
    dynamic_kept = 0
    builtin_kept = 0
    personal_dropped = 0

    def _hard_reject(w: str) -> bool:
        if eff_max_terms <= 0 or (eff_max_chars is not None and eff_max_chars <= 0):
            return True
        if spec.max_term_chars is not None and len(w) > spec.max_term_chars:
            return True
        return False

    # Pass 1: personal primary quota (<= eff_max_terms - dyn_reserve, <= 70% chars)
    personal_overflow: list[str] = []
    p_overflow_by_low: dict[str, str] = {}
    for raw_w in p_clean:
        w = _normalize_stage1_candidate(raw_w, spec, canonical_by_low)
        if w is None:
            dropped.append(raw_w)
            personal_dropped += 1
            continue
        w_low = normalize_hotword_key(w)
        if w_low in seen_out_low or w_low in p_overflow_by_low:
            continue
        if _hard_reject(w):
            seen_out_low.add(w_low)
            dropped.append(w)
            personal_dropped += 1
            continue
        add_len = len(w) + (sep_len if kept else 0)
        fits_terms = personal_kept < p_term_cap and len(kept) < eff_max_terms
        fits_chars = p_char_cap is None or used_chars + add_len <= p_char_cap
        if fits_terms and fits_chars:
            kept.append(w)
            used_chars += add_len
            seen_out_low.add(w_low)
            personal_kept += 1
        else:
            p_overflow_by_low[w_low] = w
            personal_overflow.append(w)

    # Pass 2: dynamic reserve (<= dyn_reserve terms, bounded by ALL remaining chars)
    dynamic_overflow: list[str] = []
    d_overflow_low: set[str] = set()
    for raw_w in d_clean:
        w = _normalize_stage1_candidate(raw_w, spec, canonical_by_low)
        if w is None:
            dropped.append(raw_w)
            continue
        w_low = normalize_hotword_key(w)
        if w_low in seen_out_low or w_low in d_overflow_low:
            continue
        if w_low in p_overflow_by_low:
            w = p_overflow_by_low[w_low]
        if _hard_reject(w):
            seen_out_low.add(w_low)
            dropped.append(w)
            continue
        add_len = len(w) + (sep_len if kept else 0)
        fits_terms = dynamic_kept < dyn_reserve and len(kept) < eff_max_terms
        fits_chars = eff_max_chars is None or used_chars + add_len <= eff_max_chars
        if fits_terms and fits_chars:
            kept.append(w)
            used_chars += add_len
            seen_out_low.add(w_low)
            dynamic_kept += 1
        else:
            d_overflow_low.add(w_low)
            dynamic_overflow.append(w)

    # Pass 3: backfill remaining slots/chars via personal_overflow -> dynamic_overflow -> builtin
    backfill_groups: tuple[tuple[str, Sequence[str], bool], ...] = (
        ("personal", personal_overflow, True),
        ("dynamic", dynamic_overflow, True),
        ("builtin", b_clean, False),
    )
    for bucket_name, items, pre_normalized in backfill_groups:
        for raw_w in items:
            if pre_normalized:
                w: str | None = raw_w
            else:
                w = _normalize_stage1_candidate(raw_w, spec, canonical_by_low)
                if w is None:
                    dropped.append(raw_w)
                    continue
            w_low = normalize_hotword_key(w)
            if w_low in seen_out_low:
                continue
            seen_out_low.add(w_low)

            add_len = len(w) + (sep_len if kept else 0)
            if (
                _hard_reject(w)
                or len(kept) >= eff_max_terms
                or (eff_max_chars is not None and used_chars + add_len > eff_max_chars)
            ):
                dropped.append(w)
                if bucket_name == "personal":
                    personal_dropped += 1
                continue

            kept.append(w)
            used_chars += add_len
            if bucket_name == "personal":
                personal_kept += 1
            elif bucket_name == "dynamic":
                dynamic_kept += 1
            else:
                builtin_kept += 1

    return HotwordsBudgetResult(
        provider=disp_provider,
        spec_key=spec.key,
        label=spec.label,
        kept=tuple(kept),
        dropped=tuple(dropped),
        total_input=len(kept) + len(dropped),
        used_chars=used_chars,
        max_terms=eff_max_terms,
        max_chars=eff_max_chars,
        note=spec.note,
        personal_kept=personal_kept,
        dynamic_kept=dynamic_kept,
        builtin_kept=builtin_kept,
        personal_dropped=personal_dropped,
    )


def budget_openai_keywords(
    terms: Sequence[str],
    *,
    max_terms: int | None = None,
) -> HotwordsBudgetResult:
    """Sanitize and budget canonical hotwords for OpenAI ``gpt-transcribe`` native ``keywords[]``."""
    return budget_hotwords_for_provider(
        terms,
        "openai",
        model="gpt-transcribe",
        max_terms=max_terms,
    )


def _merge_entry_sequences(entry_groups: Sequence[Sequence[HotwordEntry]]) -> list[HotwordEntry]:
    """Merge HotwordEntry sequences in priority order, CI-deduping canonical terms and merging aliases."""
    order: list[str] = []
    terms_by_low: dict[str, str] = {}
    pinned_by_low: dict[str, bool] = {}
    aliases_by_low: dict[str, list[str]] = {}
    alias_lows_by_low: dict[str, set[str]] = {}

    for group in entry_groups:
        for entry in group:
            term = entry.term.strip()
            if not term:
                continue
            low = normalize_hotword_key(term)
            if low not in terms_by_low:
                order.append(low)
                terms_by_low[low] = term
                pinned_by_low[low] = entry.pinned
                aliases_by_low[low] = []
                alias_lows_by_low[low] = set()
            elif entry.pinned:
                pinned_by_low[low] = True
            al_list = aliases_by_low[low]
            al_seen = alias_lows_by_low[low]
            for raw_alias in entry.aliases:
                alias = raw_alias.strip()
                if len(alias) < MIN_HOTWORD_ALIAS_CHARS:
                    continue
                al_low = normalize_hotword_key(alias)
                if al_low == low or al_low in al_seen:
                    continue
                if len(al_list) >= MAX_HOTWORD_ALIASES:
                    break
                al_seen.add(al_low)
                al_list.append(alias)

    all_canonical_lows = set(terms_by_low)
    merged: list[HotwordEntry] = []
    for low in order:
        clean_aliases = tuple(
            a for a in aliases_by_low[low] if normalize_hotword_key(a) not in all_canonical_lows
        )
        merged.append(
            HotwordEntry(
                term=terms_by_low[low],
                aliases=clean_aliases,
                pinned=pinned_by_low[low],
            )
        )
    return merged


def _sanitize_xml_hint_text(text: str) -> str:
    """Strip control/line-break characters and escape XML special characters for ``<vocabulary_hints>``."""
    s = _CTRL_CHAR_RE.sub(" ", text)
    for ch in _UNICODE_LINE_SEPS:
        if ch in s:
            s = s.replace(ch, " ")
    s = " ".join(s.split())
    if not s:
        return ""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _coerce_stage2_entries(entries: Sequence[HotwordEntry | str]) -> list[HotwordEntry]:
    raw_entries: list[HotwordEntry] = []
    for item in entries:
        entry = item if isinstance(item, HotwordEntry) else HotwordEntry(term=str(item))
        if _sanitize_xml_hint_text(entry.term):
            raw_entries.append(entry)
    return _merge_entry_sequences([raw_entries])


def format_stage2_entry_line(entry: HotwordEntry | str) -> str:
    """Format a single Stage 2 vocabulary hint line with XML escaping and descriptive alias text."""
    if isinstance(entry, HotwordEntry):
        term = _sanitize_xml_hint_text(entry.term)
        raw_aliases = entry.aliases
    else:
        term = _sanitize_xml_hint_text(str(entry))
        raw_aliases = ()
    if not term:
        return ""
    term_low = normalize_hotword_key(term)
    clean_aliases: list[str] = []
    seen_low: set[str] = set()
    for raw_al in raw_aliases:
        al = _sanitize_xml_hint_text(raw_al)
        if len(al) < MIN_HOTWORD_ALIAS_CHARS:
            continue
        al_low = normalize_hotword_key(al)
        if al_low == term_low or al_low in seen_low:
            continue
        seen_low.add(al_low)
        clean_aliases.append(al)
        if len(clean_aliases) >= MAX_HOTWORD_ALIASES:
            break
    if clean_aliases:
        return f"{term} (ASR has misheard as: {', '.join(clean_aliases)})"
    return term


def budget_stage2_hotwords(
    entries: Sequence[HotwordEntry | str],
    *,
    max_items: int = STAGE2_HOTWORDS_MAX_ITEMS,
    max_chars: int = STAGE2_HOTWORDS_MAX_CHARS,
) -> tuple[list[HotwordEntry], list[HotwordEntry], int]:
    """Select Stage 2 hotword entries within item and rendered-body char budgets.

    Skips individual oversized entries without halting evaluation of subsequent shorter entries.
    Returns ``(kept_entries, dropped_entries, used_chars)``.
    """
    eff_max_items = max(0, int(max_items))
    eff_max_chars = max(0, int(max_chars))
    normalized = _coerce_stage2_entries(entries)

    kept: list[HotwordEntry] = []
    dropped: list[HotwordEntry] = []
    used_chars = 0

    for entry in normalized:
        if eff_max_items <= 0 or eff_max_chars <= 0 or len(kept) >= eff_max_items:
            dropped.append(entry)
            continue
        rendered = format_stage2_entry_line(entry)
        add_len = len(rendered) + (1 if kept else 0)
        if used_chars + add_len > eff_max_chars:
            dropped.append(entry)
            continue
        kept.append(entry)
        used_chars += add_len

    return kept, dropped, used_chars


RECALLED_TAIL_MAX_ITEMS: int = 16
RECALLED_TAIL_MAX_CHARS: int = 500
_HORIZONTAL_WS_RE = re.compile(r"[ \t]+")


def _normalize_recall_text(text: str) -> str:
    return _HORIZONTAL_WS_RE.sub(" ", unicodedata.normalize("NFC", text)).strip().lower()


def _filter_overflow_conflicting_aliases(
    all_entries: Sequence[HotwordEntry],
    dropped: Sequence[HotwordEntry],
    *,
    ambiguous_aliases: Sequence[AmbiguousAlias | str] = (),
) -> tuple[HotwordEntry, ...]:
    """Filter overflow aliases that collide with another canonical term or belong to multiple terms under recall normalization."""
    if not dropped:
        return ()
    all_canon_norms: set[str] = set()
    alias_owners: dict[str, set[str]] = {}
    ambiguous_norms: set[str] = {
        _normalize_recall_text(item.alias if isinstance(item, AmbiguousAlias) else str(item))
        for item in ambiguous_aliases
    }
    for entry in all_entries:
        entry_norm = _normalize_recall_text(entry.term)
        all_canon_norms.add(entry_norm)
        for alias in entry.aliases:
            alias_owners.setdefault(_normalize_recall_text(alias), set()).add(entry_norm)

    filtered: list[HotwordEntry] = []
    for entry in dropped:
        entry_norm = _normalize_recall_text(entry.term)
        clean_aliases = tuple(
            alias
            for alias in entry.aliases
            if not (
                (
                    (al_norm := _normalize_recall_text(alias)) in all_canon_norms
                    and al_norm != entry_norm
                )
                or al_norm in ambiguous_norms
                or len(alias_owners[al_norm]) > 1
            )
        )
        if len(clean_aliases) == len(entry.aliases):
            filtered.append(entry)
        else:
            filtered.append(
                HotwordEntry(term=entry.term, aliases=clean_aliases, pinned=entry.pinned)
            )
    return tuple(filtered)


def format_stage2_vocabulary_hints_with_overflow(
    entries: Sequence[HotwordEntry | str],
    *,
    max_items: int = STAGE2_HOTWORDS_MAX_ITEMS,
    max_chars: int = STAGE2_HOTWORDS_MAX_CHARS,
    ambiguous_aliases: Sequence[AmbiguousAlias | str] = (),
) -> tuple[str, tuple[HotwordEntry, ...]]:
    """Render static manual hotwords into Block 0 ``<vocabulary_hints>`` and return overflow entries."""
    kept, dropped, _ = budget_stage2_hotwords(entries, max_items=max_items, max_chars=max_chars)
    overflow = _filter_overflow_conflicting_aliases(
        (*kept, *dropped), dropped, ambiguous_aliases=ambiguous_aliases
    )
    if not kept:
        return "", overflow
    body = "\n".join(format_stage2_entry_line(e) for e in kept)
    block = (
        '<vocabulary_hints read_only="true">\n'
        f"{STAGE2_VOCABULARY_HINTS_PREAMBLE}\n"
        f"{body}\n"
        "</vocabulary_hints>"
    )
    return block, overflow


def format_stage2_vocabulary_hints(
    entries: Sequence[HotwordEntry | str],
    *,
    max_items: int = STAGE2_HOTWORDS_MAX_ITEMS,
    max_chars: int = STAGE2_HOTWORDS_MAX_CHARS,
) -> str:
    """Render static manual hotwords into a read-only ``<vocabulary_hints>`` block for Stage 2 / single-hop."""
    block, _ = format_stage2_vocabulary_hints_with_overflow(
        entries, max_items=max_items, max_chars=max_chars
    )
    return block


def _is_ascii_word_char(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _build_lower_index_map(raw: str) -> tuple[str, list[int] | None]:
    norm = raw.lower()
    if len(norm) == len(raw):
        return norm, None
    lower_to_raw: list[int] = []
    for orig_idx, ch in enumerate(raw):
        lower_to_raw.extend([orig_idx] * len(ch.lower()))
    return norm, lower_to_raw


def _has_boundary_match(
    haystack_norm: str,
    needle_norm: str,
    *,
    haystack_raw: str = "",
    exact_raw: str = "",
    lower_to_raw: Sequence[int] | None = None,
) -> bool:
    left_ascii = _is_ascii_word_char(needle_norm[0])
    right_ascii = _is_ascii_word_char(needle_norm[-1])
    nlen = len(needle_norm)
    hlen = len(haystack_norm)
    start = 0
    while True:
        pos = haystack_norm.find(needle_norm, start)
        if pos == -1:
            return False
        end = pos + nlen
        if (
            (not left_ascii or pos == 0 or not _is_ascii_word_char(haystack_norm[pos - 1]))
            and (not right_ascii or end == hlen or not _is_ascii_word_char(haystack_norm[end]))
        ):
            if not exact_raw:
                return True
            if lower_to_raw is None:
                raw_slice = haystack_raw[pos:end]
            else:
                raw_slice = haystack_raw[lower_to_raw[pos] : lower_to_raw[end - 1] + 1]
            if raw_slice != exact_raw:
                return True
        start = pos + 1


def recall_stage2_overflow_vocabulary_hints(
    draft: str,
    overflow_entries: Sequence[HotwordEntry],
    *,
    max_items: int = RECALLED_TAIL_MAX_ITEMS,
    max_chars: int = RECALLED_TAIL_MAX_CHARS,
) -> str:
    """Recall overflow personal hotwords matched in ``draft`` for Stage 2 tail injection.

    Returns rendered entry lines (no wrapper tags or preamble) within ``max_items`` and ``max_chars``.
    """
    eff_max_items = max(0, int(max_items))
    eff_max_chars = max(0, int(max_chars))
    draft_raw = _HORIZONTAL_WS_RE.sub(" ", unicodedata.normalize("NFC", draft)) if draft else ""
    if not draft_raw.strip() or not overflow_entries or eff_max_items <= 0 or eff_max_chars <= 0:
        return ""
    draft_norm, lower_to_raw = _build_lower_index_map(draft_raw)

    candidates: list[tuple[int, int, int, int, str, HotwordEntry, tuple[str, ...]]] = []
    for orig_idx, entry in enumerate(overflow_entries):
        term_raw = _HORIZONTAL_WS_RE.sub(" ", unicodedata.normalize("NFC", entry.term)).strip()
        term_norm = term_raw.lower()
        if not term_norm:
            continue
        matched_aliases: list[str] = []
        best_alias_len = 0
        for alias in entry.aliases:
            al_norm = _normalize_recall_text(alias)
            if len(al_norm) < 2 or al_norm == term_norm:
                continue
            if _has_boundary_match(draft_norm, al_norm):
                matched_aliases.append(alias)
                best_alias_len = max(best_alias_len, len(al_norm))
        if matched_aliases:
            tier_rank = 0 if best_alias_len >= 3 else 1
            candidates.append(
                (
                    tier_rank,
                    0 if entry.pinned else 1,
                    -best_alias_len,
                    orig_idx,
                    term_norm,
                    entry,
                    tuple(matched_aliases),
                )
            )
            continue
        min_term_len = 3 if term_norm.isascii() else 2
        if len(term_norm) >= min_term_len and _has_boundary_match(
            draft_norm,
            term_norm,
            haystack_raw=draft_raw,
            exact_raw=term_raw,
            lower_to_raw=lower_to_raw,
        ):
            candidates.append(
                (
                    2,
                    0 if entry.pinned else 1,
                    -len(term_norm),
                    orig_idx,
                    term_norm,
                    entry,
                    (),
                )
            )

    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    lines: list[str] = []
    seen_terms: set[str] = set()
    used_chars = 0
    for _, _, _, _, term_low, entry, matched_aliases in candidates:
        if term_low in seen_terms:
            continue
        seen_terms.add(term_low)
        rendered = format_stage2_entry_line(
            HotwordEntry(term=entry.term, aliases=matched_aliases, pinned=entry.pinned)
        )
        if not rendered:
            continue
        add_len = len(rendered) + (1 if lines else 0)
        if used_chars + add_len > eff_max_chars:
            continue
        lines.append(rendered)
        used_chars += add_len
        if len(lines) >= eff_max_items:
            break
    return "\n".join(lines)


DYNAMIC_TAIL_VOCAB_PREFIX: str = "Additional context terms (read-only): "
DYNAMIC_TAIL_MAX_ITEMS: int = 16
DYNAMIC_TAIL_MAX_CHARS: int = 400


def extract_vocab_block_stats(blocks: Sequence[str]) -> tuple[set[str], int, int]:
    """Extract lowercase canonical terms and consumed item/char counts from ``<vocabulary_hints>`` blocks."""
    lows: set[str] = set()
    used_items = 0
    used_chars = 0
    entry_lines = 0
    for blk in blocks:
        if not blk.lstrip().startswith("<vocabulary_hints"):
            continue
        for raw_ln in blk.splitlines():
            ln = raw_ln.strip()
            if (
                not ln
                or ln.lower().startswith("<vocabulary_hints")
                or ln.lower() == "</vocabulary_hints>"
                or ln == STAGE2_VOCABULARY_HINTS_PREAMBLE
            ):
                continue
            used_chars += len(ln) + (1 if entry_lines else 0)
            entry_lines += 1
            head = ln.split(" (ASR has misheard as:", 1)[0].strip()
            lows.add(normalize_hotword_key(html.unescape(head)))
            used_items += 1
    return lows, used_items, used_chars


def _is_safe_dynamic_tail_term(raw: str) -> bool:
    if not raw or "," in raw or "<" in raw or ">" in raw:
        return False
    return not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw)


def format_dynamic_tail_vocabulary(
    dynamic_terms: Sequence[str],
    *,
    mode: str = "agent",
    vocabulary_block: str = "",
    manual_entries: Sequence[HotwordEntry] = (),
    personal_hotwords: Sequence[str] = (),
    max_items: int = DYNAMIC_TAIL_MAX_ITEMS,
    max_chars: int = DYNAMIC_TAIL_MAX_CHARS,
    prefix: str = DYNAMIC_TAIL_VOCAB_PREFIX,
    include_prefix_in_char_budget: bool = True,
) -> str:
    """Format deduplicated dynamic context terms within item/char and Block 0 remaining budgets.

    Excludes personal canonical terms and all manual aliases (case-insensitively), rejects
    control/newline/comma/tag injection entries, and never truncates individual terms.
    """
    if (mode or "agent").strip().lower() == "general" or not dynamic_terms:
        return ""
    blocks = (vocabulary_block,) if vocabulary_block.strip() else ()
    blk_lows, used_items, used_chars = extract_vocab_block_stats(blocks)
    rem_items = max(0, STAGE2_HOTWORDS_MAX_ITEMS - used_items)
    rem_chars = max(0, STAGE2_HOTWORDS_MAX_CHARS - used_chars - (1 if used_chars > 0 else 0))
    eff_max_items = min(max(0, int(max_items)), rem_items)
    eff_max_chars = min(max(0, int(max_chars)), rem_chars)
    prefix_cost = len(prefix) if include_prefix_in_char_budget else 0
    if eff_max_items <= 0 or eff_max_chars <= prefix_cost:
        return ""

    covered_lows = (
        blk_lows
        | {normalize_hotword_key(e.term) for e in manual_entries}
        | {normalize_hotword_key(a) for e in manual_entries for a in e.aliases}
        | {normalize_hotword_key(w) for w in personal_hotwords if w.strip()}
    )

    kept: list[str] = []
    used = prefix_cost
    for raw in dedupe_hotwords_ci(dynamic_terms):
        if not _is_safe_dynamic_tail_term(raw):
            continue
        if normalize_hotword_key(raw) in covered_lows:
            continue
        esc = " ".join(raw.replace("&", "&amp;").split())
        add = len(esc) + (2 if kept else 0)
        if used + add > eff_max_chars:
            continue
        kept.append(esc)
        used += add
        if len(kept) >= eff_max_items:
            break
    return f"{prefix}{', '.join(kept)}" if kept else ""


def summarize_stage2_hotwords_budget(
    doc_or_path: HotwordsTable | str | Path | None,
    *,
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
    max_items: int = STAGE2_HOTWORDS_MAX_ITEMS,
    max_chars: int = STAGE2_HOTWORDS_MAX_CHARS,
) -> Stage2HotwordsBudgetSummary:
    """Summarize Stage 2 Block 0 vocabulary budget usage for the unified personal hotwords table."""
    if doc_or_path is None:
        table = HotwordsTable()
    elif isinstance(doc_or_path, HotwordsTable):
        table = doc_or_path
    else:
        table = load_hotwords_table(doc_or_path, env=env, use_cache=use_cache)

    eff_max_items = max(0, int(max_items))
    eff_max_chars = max(0, int(max_chars))
    ordered = order_stage2_entries(table.entries)
    kept, dropped, used_chars = budget_stage2_hotwords(
        ordered,
        max_items=eff_max_items,
        max_chars=eff_max_chars,
    )
    return Stage2HotwordsBudgetSummary(
        kept_count=len(kept),
        dropped_count=len(dropped),
        total_input=len(kept) + len(dropped),
        used_chars=used_chars,
        max_items=eff_max_items,
        max_chars=eff_max_chars,
        dropped=tuple(e.term for e in dropped),
        warnings_count=table.warnings_count,
    )


def format_stage2_budget_line(summary: Stage2HotwordsBudgetSummary, *, name: str = "") -> str:
    """Format a compact Stage 2 budget line such as ``stage2: 12/350 items, 240/3000 chars [OK]``."""
    if name:
        label = name
    elif summary.scopes:
        label = f"stage2 ({summary.mode}: {'+'.join(summary.scopes)})"
    else:
        label = "stage2"
    base = f"{label}: {summary.kept_count}/{summary.max_items} items, {summary.used_chars}/{summary.max_chars} chars"
    if summary.truncated:
        preview = ", ".join(summary.dropped[:5])
        more = f", +{summary.dropped_count - 5} more" if summary.dropped_count > 5 else ""
        return f"{base} [TRUNCATED: {summary.dropped_count} dropped: {preview}{more}]"
    return f"{base} [OK]"


def format_budget_line(res: HotwordsBudgetResult, *, name: str = "") -> str:
    """Format a compact human-readable quota line such as ``doubao: 12/50 terms, 68/1000 chars [OK]``."""
    label = name or res.provider
    if res.max_terms <= 0:
        tail = f" ({res.note})" if res.note else ""
        if res.dropped_count > 0:
            return f"{label}: 0/0 terms (not passed by this route; {res.dropped_count} manual terms unused){tail}"
        return f"{label}: 0/0 terms (not passed by this route){tail}"
    char_part = f", {res.used_chars}/{res.max_chars} chars" if res.max_chars is not None else ""
    base = f"{label}: {res.kept_count}/{res.max_terms} terms{char_part}"
    if res.truncated:
        preview = ", ".join(res.dropped[:5])
        more = f", +{res.dropped_count - 5} more" if res.dropped_count > 5 else ""
        return f"{base} [TRUNCATED: {res.dropped_count} dropped: {preview}{more}]"
    return f"{base} [OK]"

