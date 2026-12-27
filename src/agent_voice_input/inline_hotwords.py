"""Deterministic core for voice-managed personal hotwords (multilingual AI-native Arm B1).

Pure Python 3.10+ standard library implementation:
- Static highest-priority system prompt addendum (100% invariant across turns for prefix-cache hit)
- Bounded, TTL-scoped, secret-filtered in-memory recent-utterance ring buffer with
  ASCII-identifier-boundary-safe head-tail truncation and shared grounding text
- Unconditional sentinel stripping, strict single-trailing-block protocol & grounding validation,
  anti-swallow fallback on malformed/all-rejected ops, and idempotent op folding
- Single-lock atomic CAS updates to ``personal.txt`` with ``suppress.txt`` & ``# keep``/``!`` protection
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import unicodedata

from ._remote_probe import _neutralize_reserved_boundary_tags
from . import hotwords as hw
from . import hotwords_edit as hwe
from .config import ConfigError, redact_secrets
from .prompts import INLINE_HOTWORDS_SYSTEM_ADDENDUM

# ---------------------------------------------------------------------------
# Protocol constants & static system-prompt addendum
# ---------------------------------------------------------------------------

HOTWORD_OPS_OPEN: str = "<avi_hotword_ops>"
HOTWORD_OPS_CLOSE: str = "</avi_hotword_ops>"
MAX_INLINE_HOTWORD_OPS: int = 5
VALID_INLINE_HOTWORD_OPS: frozenset[str] = frozenset(
    {"add_term", "add_alias", "set_case", "remove_term", "remove_alias"}
)
SECRET_REJECTED_REASON: str = "secret_detected"
SECRET_REJECTED_TOAST: str = "含敏感信息，已跳过词库写入"
LOCK_BUSY_SKIPPED_REASON: str = "lock_busy"
LOCK_BUSY_TOAST: str = "热词库正忙，已跳过本次写入"
INLINE_HOTWORDS_LOCK_TIMEOUT_SEC: float = 2.5

INLINE_HOTWORD_REASON_RE: re.Pattern[str] = re.compile(r"^[a-z0-9_]{1,40}$")
INLINE_HOTWORD_REASONS_MAX_ITEMS: int = 8
INLINE_HOTWORD_REASON_CODES: frozenset[str] = frozenset(
    {
        "protocol_literal_in_draft",
        "forged_boundary_tag",
        "non_trailing_sentinel",
        "multiple_sentinels",
        "unclosed_sentinel",
        "malformed_sentinel",
        "invalid_json",
        "invalid_payload",
        "unsupported_version",
        "invalid_ops_list",
        "secret_blocked",
        "invalid_op",
        "invalid_term",
        "invalid_alias",
        "short_ascii_alias",
        "self_alias",
        "ungrounded",
        "folded_remove_add",
        "suppress_unreadable",
        "suppressed",
        "conflict",
        "entry_limit",
        "max_aliases",
        "protected",
        "duplicate",
        "not_found",
        "lock_busy",
        "write_error",
    }
)


def cap_inline_hotword_reasons(
    reasons: Sequence[Any] | None,
    *,
    limit: int = INLINE_HOTWORD_REASONS_MAX_ITEMS,
    redact_fn: Callable[[str], str] | None = None,
) -> tuple[str, ...]:
    """Return up to ``limit`` whitelisted, deduplicated inline-hotword reason codes in order."""
    if not reasons or limit <= 0:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in reasons:
        if len(out) >= limit:
            break
        if not isinstance(item, str):
            continue
        tag = item.strip()
        if (
            tag
            and tag not in seen
            and tag in INLINE_HOTWORD_REASON_CODES
            and INLINE_HOTWORD_REASON_RE.fullmatch(tag)
            and (redact_fn is None or redact_fn(tag) == tag)
        ):
            seen.add(tag)
            out.append(tag)
    return tuple(out)

DEFAULT_RECENT_UTTERANCE_MAXLEN: int = 2
DEFAULT_RECENT_UTTERANCE_TTL_SEC: float = 180.0
MAX_RECENT_UTTERANCE_FIELD_CHARS: int = 180
_MAX_RECENT_BUCKETS: int = 32
_MAX_TOAST_CHARS_ZH: int = 60
_MAX_TOAST_CHARS_EN: int = 90
_MAX_TOAST_CHARS: int = _MAX_TOAST_CHARS_ZH
_TOAST_TRUNC_RSTRIP_CHARS: str = "、；：,;:- "

_SYSTEM_TOAST_COPY: dict[str, tuple[str, str]] = {
    "secret_blocked": (
        SECRET_REJECTED_TOAST,
        "Sensitive content — hotwords update skipped",
    ),
    "lock_busy": (
        LOCK_BUSY_TOAST,
        "Hotwords busy — please retry",
    ),
    "write_error": (
        "热词更新失败",
        "Hotwords update failed",
    ),
    "not_applied": (
        "热词指令未生效",
        "Hotwords command not applied",
    ),
    "conflict_rejected": (
        "热词指令冲突，已跳过",
        "Conflicting hotword command — skipped",
    ),
    "ungrounded_rejected": (
        "未在口述中匹配到词条，已跳过",
        "Hotword not found in speech — skipped",
    ),
    "short_ascii_alias_rejected": (
        "英文别名过短（需至少 3 字符），已跳过",
        "ASCII alias too short (min 3 chars) — skipped",
    ),
}

_HOTWORD_OPS_OPEN_MARKER_RE = re.compile(r"<avi_hotword_ops", re.IGNORECASE)
_HOTWORD_OPS_CLOSE_MARKER_RE = re.compile(r"</avi_hotword_ops", re.IGNORECASE)
_HOTWORD_OPS_ANY_MARKER_RE = re.compile(r"</?avi_hotword_ops", re.IGNORECASE)
# Shared single-line closing-tag whitespace rule: horizontal whitespace only (never crosses \r/\n).
_HOTWORD_OPS_CLOSE_WS_PATTERN = r"[ \t]*"
_HOTWORD_OPS_SAME_LINE_TAG_BODY = r"[^>\r\n]*"
_HOTWORD_OPS_LENIENT_CLOSE_SUFFIX = (
    rf"(?:{_HOTWORD_OPS_CLOSE_WS_PATTERN}>|\b{_HOTWORD_OPS_SAME_LINE_TAG_BODY}>)"
)
_STRICT_HOTWORD_OPS_OPEN_RE = re.compile(r"<avi_hotword_ops>", re.IGNORECASE)
_STRICT_HOTWORD_OPS_CLOSE_RE = re.compile(
    rf"</avi_hotword_ops{_HOTWORD_OPS_CLOSE_WS_PATTERN}>", re.IGNORECASE
)

# Lenient cleanup regexes — strictly for stripping/sanitizing, NEVER for authorizing ops.
# Closing tags share the same single-line boundary (no \r or \n before '>') as strict authorization.
_HOTWORD_OPS_BLOCK_RE = re.compile(
    rf"<avi_hotword_ops\b{_HOTWORD_OPS_SAME_LINE_TAG_BODY}?(?<!/)>(.*?)"
    rf"(</avi_hotword_ops{_HOTWORD_OPS_LENIENT_CLOSE_SUFFIX}|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_HOTWORD_OPS_UNCLOSED_OPEN_TAIL_RE = re.compile(
    rf"<avi_hotword_ops(?:\s+[A-Za-z_][A-Za-z0-9_-]*={_HOTWORD_OPS_SAME_LINE_TAG_BODY})?\s*\Z",
    re.IGNORECASE,
)
_HOTWORD_OPS_STRAY_CLOSE_RE = re.compile(
    rf"</avi_hotword_ops(?:{_HOTWORD_OPS_LENIENT_CLOSE_SUFFIX}|\s*\Z|)",
    re.IGNORECASE,
)
_HOTWORD_OPS_STRAY_RE = re.compile(
    rf"</?avi_hotword_ops(?:{_HOTWORD_OPS_LENIENT_CLOSE_SUFFIX}|\s*\Z|)",
    re.IGNORECASE,
)
_EMPTY_DRAFT_SHELL_RE = re.compile(
    r"<asr_draft_to_clean\b[^>]*>\s*</asr_draft_to_clean\s*>", re.IGNORECASE | re.DOTALL
)
_EMPTY_CODE_FENCE_RE = re.compile(
    r"(?:^|\n)[ \t]*```[^\n`]*(?:\n[ \t]*)*```[ \t]*(?=\n|\Z)|```[ \t]*```"
)
_RECENT_PROSE_PUNCT_RE = re.compile(
    r"(?<![A-Za-z0-9，。！？、；：])[，。！？、；：]+|"
    r"[，。！？、；：]+(?![A-Za-z0-9，。！？、；：])|"
    r"[,!?;:]+(?=\s|[，。！？、；：]|\Z)|"
    r"(?<=[^\s.])\.(?=\s|[，。！？、；：]|\Z)"
)
_RECENT_CJK_SPACE_RE = re.compile(
    r"(?<=[\u3400-\u9fff\uf900-\ufaff])\s+(?=[\u3400-\u9fff\uf900-\ufaff])"
)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_NON_ASCII_TO_ASCII_ALNUM_RE = re.compile(r"([^\x00-\x7f])([A-Za-z0-9_])")
_ASCII_ALNUM_TO_NON_ASCII_RE = re.compile(r"([A-Za-z0-9_])([^\x00-\x7f])")
_INLINE_EXTRA_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})(?![A-Za-z0-9_])"
)
_KEEP_COMMENT_RE = re.compile(r"#.*\bkeep\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# In-memory recent-utterance ring buffer & safe head-tail truncation
# ---------------------------------------------------------------------------


def _is_cjk_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x3040 <= cp <= 0x30FF
        or 0x3130 <= cp <= 0x318F
        or 0x31F0 <= cp <= 0x31FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xAC00 <= cp <= 0xD7AF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFF66 <= cp <= 0xFF9F
        or 0x20000 <= cp <= 0x323AF
    )


_RECENT_TOKEN_CONNECTORS: frozenset[str] = frozenset("._+-")


def _is_non_cjk_word_char(ch: str) -> bool:
    if _is_cjk_char(ch):
        return False
    if ch == "_":
        return True
    return unicodedata.category(ch)[0] in ("L", "N", "M")


def _is_recent_token_char(text: str, idx: int) -> bool:
    ch = text[idx]
    if _is_non_cjk_word_char(ch):
        return True
    if ch not in _RECENT_TOKEN_CONNECTORS:
        return False
    return (idx > 0 and _is_non_cjk_word_char(text[idx - 1])) or (
        idx + 1 < len(text) and _is_non_cjk_word_char(text[idx + 1])
    )


def _strip_orphan_ops_before_close(text: str) -> str:
    """Strip an orphan ``{"v":...,"ops":[...]}`` JSON object immediately before a stray ``</avi_hotword_ops``."""
    out = text
    while (m := _HOTWORD_OPS_STRAY_CLOSE_RE.search(out)) is not None:
        prefix = out[: m.start()].rstrip()
        cut_start = m.start()
        if prefix.endswith("}"):
            pos = prefix.find("{")
            while pos != -1:
                try:
                    parsed = json.loads(prefix[pos:])
                except ValueError:
                    pos = prefix.find("{", pos + 1)
                    continue
                if isinstance(parsed, Mapping) and "v" in parsed and "ops" in parsed:
                    cut_start = pos
                    break
                pos = prefix.find("{", pos + 1)
        out = out[:cut_start] + out[m.end() :]
    return out


def _strip_hotword_protocol_raw(text: str, *, replacement: str = "") -> tuple[str, bool]:
    """Leniently strip ``<avi_hotword_ops>`` blocks, unclosed tails, orphan payloads, and stray tags."""
    if not text or not _HOTWORD_OPS_ANY_MARKER_RE.search(text):
        return text, False
    had_unclosed = any(not m.group(2) for m in _HOTWORD_OPS_BLOCK_RE.finditer(text))
    cleaned = _HOTWORD_OPS_BLOCK_RE.sub(replacement, text)
    if _HOTWORD_OPS_UNCLOSED_OPEN_TAIL_RE.search(cleaned):
        had_unclosed = True
        cleaned = _HOTWORD_OPS_UNCLOSED_OPEN_TAIL_RE.sub(replacement, cleaned)
    cleaned = _strip_orphan_ops_before_close(cleaned)
    cleaned = _HOTWORD_OPS_STRAY_RE.sub(replacement, cleaned)
    return cleaned, had_unclosed


def _flatten_recent_text(text: str) -> str:
    return (text or "").strip().replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _truncate_recent_field(
    text: str,
    max_chars: int = MAX_RECENT_UTTERANCE_FIELD_CHARS,
) -> str:
    """Head-tail truncate ``text`` to <= ``max_chars`` without splitting non-CJK word tokens.

    Prevents truncation from slicing an identifier like ``GoLand`` into ``Go`` or ``café`` into
    ``caf`` and manufacturing a false word-boundary grounding match.
    """
    cleaned = _flatten_recent_text(text)
    limit = max(1, int(max_chars))
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 2:
        return ""
    sep = " … " if limit >= 7 else "…"
    avail = limit - len(sep)
    head_budget = avail // 2
    tail_budget = avail - head_budget

    head_end = head_budget
    if (
        head_end > 0
        and _is_recent_token_char(cleaned, head_end - 1)
        and _is_recent_token_char(cleaned, head_end)
    ):
        while head_end > 0 and _is_recent_token_char(cleaned, head_end - 1):
            head_end -= 1
    head = cleaned[:head_end].rstrip()

    n = len(cleaned)
    tail_start = n - tail_budget
    if (
        tail_start < n
        and _is_recent_token_char(cleaned, tail_start - 1)
        and _is_recent_token_char(cleaned, tail_start)
    ):
        while tail_start < n and _is_recent_token_char(cleaned, tail_start):
            tail_start += 1
    tail = cleaned[tail_start:].lstrip()

    if head and tail:
        return f"{head}{sep}{tail}"
    if head:
        return f"{head}…"
    if tail:
        return f"…{tail}"
    return ""


def _prepare_recent_field(
    text: str,
    max_chars: int = MAX_RECENT_UTTERANCE_FIELD_CHARS,
) -> str:
    """Strip ``<avi_hotword_ops>`` protocol blocks/tails BEFORE lossy head-tail truncation."""
    stripped, _ = _strip_hotword_protocol_raw(text or "", replacement=" ")
    if stripped != (text or ""):
        stripped = _MULTI_SPACE_RE.sub(" ", stripped)
    return _truncate_recent_field(stripped, max_chars=max_chars)


def _normalize_for_punct_compare(text: str) -> str:
    s = _RECENT_PROSE_PUNCT_RE.sub("", text.strip())
    s = " ".join(s.split())
    return _RECENT_CJK_SPACE_RE.sub("", s)


def _is_punct_equivalent(draft: str, final: str) -> bool:
    """Return True only when ``final`` differs from ``draft`` by clear prose punctuation or CJK spacing.

    Conservative by design: preserves ``final`` whenever whitespace, dots, apostrophes, slashes,
    or digit separators could affect identifier, path, number, or word boundaries.
    """
    if draft == final:
        return True
    return _normalize_for_punct_compare(draft) == _normalize_for_punct_compare(final)


@dataclass(frozen=True)
class RecentUtterance:
    draft: str
    final: str
    timestamp: float
    mode: str
    scope_key: str


class RecentUtteranceBuffer:
    """Thread-safe, TTL-scoped, secret-filtered in-memory ring buffer for cross-turn references."""

    def __init__(
        self,
        *,
        maxlen: int = DEFAULT_RECENT_UTTERANCE_MAXLEN,
        ttl_sec: float = DEFAULT_RECENT_UTTERANCE_TTL_SEC,
        max_field_chars: int = MAX_RECENT_UTTERANCE_FIELD_CHARS,
    ) -> None:
        self._maxlen = max(1, int(maxlen))
        self._ttl_sec = max(0.0, float(ttl_sec))
        self._max_field_chars = max(1, int(max_field_chars))
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque[RecentUtterance]] = {}

    def _is_expired(self, item_ts: float, now_ts: float) -> bool:
        if self._ttl_sec <= 0.0:
            return True
        return (now_ts - item_ts) > self._ttl_sec

    def _prune_bucket_locked(self, key: tuple[str, str], now_ts: float) -> deque[RecentUtterance] | None:
        bucket = self._buckets.get(key)
        if bucket is None:
            return None
        while bucket and self._is_expired(bucket[0].timestamp, now_ts):
            bucket.popleft()
        if not bucket:
            self._buckets.pop(key, None)
            return None
        return bucket

    def record(
        self,
        draft: str,
        final: str,
        *,
        mode: str,
        scope_key: str,
        redact_fn: Callable[[str], str] | None = None,
        now: float | None = None,
    ) -> bool:
        """Record one utterance in memory; skips entire entry when ``redact_fn`` flags secrets."""
        raw_d = (draft or "").strip()
        raw_f = (final or "").strip()
        if not raw_d and not raw_f:
            return False
        if redact_fn is not None:
            if _contains_secret(raw_d, redact_fn) or _contains_secret(raw_f, redact_fn):
                return False
        d = _prepare_recent_field(raw_d, max_chars=self._max_field_chars)
        f = _prepare_recent_field(raw_f, max_chars=self._max_field_chars)
        if not d and not f:
            return False
        norm_mode = (mode or "agent").strip().lower()
        norm_scope = (scope_key or "").strip()
        key = (norm_mode, norm_scope)

        with self._lock:
            ts = time.monotonic() if now is None else float(now)
            for existing_key in list(self._buckets):
                self._prune_bucket_locked(existing_key, ts)
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= _MAX_RECENT_BUCKETS:
                    oldest_key = min(
                        self._buckets,
                        key=lambda k: self._buckets[k][-1].timestamp,
                    )
                    self._buckets.pop(oldest_key, None)
                bucket = deque(maxlen=self._maxlen)
                self._buckets[key] = bucket
            bucket.append(
                RecentUtterance(
                    draft=d,
                    final=f,
                    timestamp=ts,
                    mode=norm_mode,
                    scope_key=norm_scope,
                )
            )
        return True

    def query(
        self,
        *,
        mode: str,
        scope_key: str,
        now: float | None = None,
    ) -> tuple[RecentUtterance, ...]:
        """Return unexpired recent utterances strictly matching ``(mode, scope_key)``."""
        ts = time.monotonic() if now is None else float(now)
        key = ((mode or "agent").strip().lower(), (scope_key or "").strip())
        with self._lock:
            bucket = self._prune_bucket_locked(key, ts)
            return tuple(bucket) if bucket else ()

    def clear_scope(self, scope_key: str) -> None:
        """Thread-safely drop all buffered utterances matching ``scope_key``."""
        norm_scope = (scope_key or "").strip()
        if not norm_scope:
            return
        with self._lock:
            for existing_key in [k for k in self._buckets if k[1] == norm_scope]:
                self._buckets.pop(existing_key, None)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()


def _escape_recent_dictation_text(text: str) -> str:
    """Neutralize all reserved boundary opening/closing tags inside ``<recent_dictation>`` payload."""
    cleaned = _flatten_recent_text(text)
    if not cleaned:
        return ""
    return _neutralize_reserved_boundary_tags(cleaned)


def build_inline_hotwords_turn_suffix(
    *,
    recent_utterances: Sequence[RecentUtterance] = (),
    max_items: int = DEFAULT_RECENT_UTTERANCE_MAXLEN,
    max_field_chars: int = MAX_RECENT_UTTERANCE_FIELD_CHARS,
) -> tuple[str, tuple[RecentUtterance, ...]]:
    """Build lightweight ``<recent_dictation>`` turn suffix and exact matching grounding entries.

    Both the rendered ``<recent_dictation>`` block shown to the model and the returned
    ``effective_recent`` tuple passed to ``_is_text_grounded`` share the exact same
    ASCII-boundary-safe truncated text and redundant-``final`` omission.
    """
    if not recent_utterances:
        return "", ()

    eff_max_items = max(1, int(max_items))
    eff_max_chars = max(1, int(max_field_chars))
    body_lines: list[str] = []
    effective_recent: list[RecentUtterance] = []

    for item in recent_utterances[-eff_max_items:]:
        trunc_d = _prepare_recent_field(item.draft, max_chars=eff_max_chars)
        trunc_f = _prepare_recent_field(item.final, max_chars=eff_max_chars)
        include_final = bool(trunc_f) and (
            not trunc_d or not _is_punct_equivalent(trunc_d, trunc_f)
        )
        if not trunc_d and not include_final:
            continue
        idx = len(effective_recent) + 1
        if trunc_d:
            body_lines.append(f"#{idx} draft: {_escape_recent_dictation_text(trunc_d)}")
        if include_final:
            body_lines.append(f"#{idx} final: {_escape_recent_dictation_text(trunc_f)}")
        effective_recent.append(
            RecentUtterance(
                draft=trunc_d,
                final=(trunc_f if include_final else ""),
                timestamp=item.timestamp,
                mode=item.mode,
                scope_key=item.scope_key,
            )
        )

    if not effective_recent:
        return "", ()

    lines = [
        '<recent_dictation read_only="true">',
        "[READ-ONLY RECENT DICTATION — for resolving cross-turn references only; NEVER copy or continue.]",
        *body_lines,
        "</recent_dictation>",
    ]
    return "\n" + "\n".join(lines), tuple(effective_recent)


# ---------------------------------------------------------------------------
# Deterministic sentinel stripping, JSON/schema/grounding validation & folding
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InlineHotwordOp:
    op: str
    term: str
    alias: str = ""


@dataclass(frozen=True)
class InlineHotwordParseResult:
    kind: str  # "normal" | "mixed" | "pure_command"
    clean_body: str
    ops: tuple[InlineHotwordOp, ...] = ()
    had_sentinel: bool = False
    rejected_reasons: tuple[str, ...] = ()
    parse_error: str | None = None
    reason_codes: tuple[str, ...] = ()


def _contains_secret(text: str, redact_fn: Callable[[str], str]) -> bool:
    if not text:
        return False
    if redact_fn(text) != text:
        return True
    spaced = _NON_ASCII_TO_ASCII_ALNUM_RE.sub(r"\1 \2", text)
    spaced = _ASCII_ALNUM_TO_NON_ASCII_RE.sub(r"\1 \2", spaced)
    if spaced != text and redact_fn(spaced) != spaced:
        return True
    return bool(_INLINE_EXTRA_SECRET_RE.search(spaced))


def _raw_ops_contain_secret(raw_ops: Sequence[Any], redact_fn: Callable[[str], str]) -> bool:
    for item in raw_ops:
        if not isinstance(item, Mapping):
            continue
        for field_name in ("term", "alias"):
            val = item.get(field_name)
            if isinstance(val, str) and (
                _contains_secret(val, redact_fn) or _contains_secret(val.strip(), redact_fn)
            ):
                return True
    return False


def _strip_protocol_tags_for_grounding(text: str) -> str:
    if not text:
        return ""
    cleaned, _ = _strip_hotword_protocol_raw(text, replacement=" ")
    return cleaned


def _has_inline_grounding_match(haystack_norm: str, needle_norm: str) -> bool:
    """Multilingual lowercased grounding match preserving CJK substrings and non-CJK word boundaries."""
    if not haystack_norm or not needle_norm:
        return False
    check_left = not _is_cjk_char(needle_norm[0])
    check_right = not _is_cjk_char(needle_norm[-1])
    left_is_symbol = check_left and not _is_non_cjk_word_char(needle_norm[0])
    right_is_symbol = check_right and not _is_non_cjk_word_char(needle_norm[-1])
    nlen = len(needle_norm)
    hlen = len(haystack_norm)
    start = 0
    while True:
        pos = haystack_norm.find(needle_norm, start)
        if pos == -1:
            return False
        end = pos + nlen
        left_ok = (
            not check_left
            or pos == 0
            or (
                not _is_non_cjk_word_char(haystack_norm[pos - 1])
                and (not left_is_symbol or haystack_norm[pos - 1] != needle_norm[0])
            )
        )
        right_ok = (
            not check_right
            or end == hlen
            or (
                not _is_non_cjk_word_char(haystack_norm[end])
                and (not right_is_symbol or haystack_norm[end] != needle_norm[-1])
            )
        )
        if left_ok and right_ok:
            return True
        start = pos + 1


def _is_text_grounded(
    needle_text: str,
    *,
    draft: str,
    recent_utterances: Sequence[RecentUtterance],
) -> bool:
    """Return True iff ``needle_text`` appears (NFC lowercased, multilingual word-bounded) outside protocol tags."""
    needle = unicodedata.normalize("NFC", needle_text).lower()
    if not needle:
        return False
    for raw_text in (
        draft,
        *(field for item in recent_utterances for field in (item.draft, item.final)),
    ):
        if raw_text:
            hay = unicodedata.normalize(
                "NFC", _strip_protocol_tags_for_grounding(raw_text)
            ).lower()
            if hay and _has_inline_grounding_match(hay, needle):
                return True
    return False


def _validate_and_fold_ops(
    raw_ops: list[Any],
    *,
    draft: str,
    recent_utterances: Sequence[RecentUtterance],
    redact_fn: Callable[[str], str] | None = None,
) -> tuple[tuple[InlineHotwordOp, ...], tuple[str, ...], tuple[str, ...]]:
    eff_redact = redact_fn if redact_fn is not None else redact_secrets
    if _contains_secret(draft, eff_redact) or _raw_ops_contain_secret(raw_ops, eff_redact):
        return (), (SECRET_REJECTED_REASON,), ("secret_blocked",)

    validated: list[InlineHotwordOp] = []
    rejected: list[str] = []
    reason_codes: list[str] = []
    rejected_paired_lows: set[str] = set()

    # Deliberate design exception: ``add_term.term``, ``add_alias.term``, and ``set_case.term``
    # are intentionally NOT required to appear verbatim in ``asr_draft`` because Stage 1 ASR
    # frequently garbles the canonical spelling (e.g. "PyZerokit", "headless", "KestrelDB") that
    # the Stage 2 model restores from speech/context. By contrast, ``add_alias.alias``,
    # ``remove_term.term``, ``remove_alias.term``, and ``remove_alias.alias`` MUST be strictly
    # grounded in ``asr_draft + recent_utterances`` (ASCII word-bounded + CJK substring).
    for idx, item in enumerate(raw_ops):
        if not isinstance(item, Mapping):
            rejected.append(f"op[{idx}]: expected object")
            reason_codes.append("invalid_op")
            continue
        op_raw = item.get("op")
        op = op_raw.strip().lower() if isinstance(op_raw, str) else ""
        if op not in VALID_INLINE_HOTWORD_OPS:
            rejected.append(f"op[{idx}]: invalid op {op_raw!r}")
            reason_codes.append("invalid_op")
            continue
        raw_term = item.get("term")
        if not isinstance(raw_term, str) or not raw_term.strip():
            rejected.append(f"op[{idx}]: missing term")
            reason_codes.append("invalid_term")
            continue
        try:
            term = hw.validate_hotword_term(raw_term)
        except ValueError as exc:
            if op in ("add_term", "set_case"):
                raw_low = raw_term.strip().lower()
                rejected_paired_lows.add(raw_low)
                if raw_low.startswith(r"\!"):
                    rejected_paired_lows.add(raw_low[1:])
            rejected.append(f"op[{idx}]: invalid term ({exc})")
            reason_codes.append("invalid_term")
            continue

        if op in ("add_alias", "remove_alias"):
            raw_alias = item.get("alias")
            if not isinstance(raw_alias, str) or not raw_alias.strip():
                rejected.append(f"op[{idx}]: missing alias")
                reason_codes.append("invalid_alias")
                continue
            try:
                alias = hw.validate_hotword_alias(raw_alias)
            except ValueError as exc:
                rejected.append(f"op[{idx}]: invalid alias ({exc})")
                reason_codes.append("invalid_alias")
                continue
            if alias.lower() == term.lower():
                rejected.append(f"op[{idx}]: self-referential alias {alias!r}")
                reason_codes.append("self_alias")
                continue
            if op == "add_alias" and hw.is_short_ascii_hotword_alias(alias):
                rejected.append(f"op[{idx}]: short_ascii_alias")
                reason_codes.append("short_ascii_alias")
                continue
            if op == "add_alias" and not _is_text_grounded(
                alias, draft=draft, recent_utterances=recent_utterances
            ):
                rejected.append(f"op[{idx}]: ungrounded alias {alias!r}")
                reason_codes.append("ungrounded")
                continue
            if op == "remove_alias" and not (
                _is_text_grounded(term, draft=draft, recent_utterances=recent_utterances)
                and _is_text_grounded(alias, draft=draft, recent_utterances=recent_utterances)
            ):
                rejected.append(f"op[{idx}]: ungrounded remove_alias")
                reason_codes.append("ungrounded")
                continue
            validated.append(InlineHotwordOp(op=op, term=term, alias=alias))
        else:
            if op == "set_case":
                raw_alias = item.get("alias")
                if raw_alias is not None and (not isinstance(raw_alias, str) or raw_alias.strip()):
                    rejected_paired_lows.add(term.lower())
                    rejected.append(f"op[{idx}]: set_case does not accept alias")
                    reason_codes.append("invalid_alias")
                    continue
            if op == "remove_term" and not _is_text_grounded(
                term, draft=draft, recent_utterances=recent_utterances
            ):
                rejected.append(f"op[{idx}]: ungrounded remove_term")
                reason_codes.append("ungrounded")
                continue
            validated.append(InlineHotwordOp(op=op, term=term))

    # Step A (before add_term + add_alias folding):
    # - Forward remove_term(X) + add_term(x) with X.lower() == x.lower(), no same-case overlap
    #   between remove_term and add_term sets, and no rejected set_case/add_term for that term_low
    #   folds safely into set_case(x) without deleting metadata, recording "folded_remove_add".
    # - Any contradictory pair (remove_term + set_case, remove_term + rejected set_case/add_term,
    #   same-case remove_term + add_term, or reverse/interleaved order) rejects ALL ops for that
    #   term_low (including add_alias/remove_alias) with "conflict" while keeping other terms' ops.
    by_low_indices: dict[str, dict[str, list[int]]] = {}
    all_indices_by_low: dict[str, list[int]] = {}
    for i, op_obj in enumerate(validated):
        low = op_obj.term.lower()
        all_indices_by_low.setdefault(low, []).append(i)
        if op_obj.op in ("remove_term", "add_term", "set_case"):
            by_low_indices.setdefault(low, {}).setdefault(op_obj.op, []).append(i)

    drop_indices: set[int] = set()
    replace_with_set_case: dict[int, InlineHotwordOp] = {}
    for low, kind_map in by_low_indices.items():
        rm_idxs = kind_map.get("remove_term", ())
        if not rm_idxs:
            continue
        add_idxs = kind_map.get("add_term", ())
        sc_idxs = kind_map.get("set_case", ())
        if sc_idxs or low in rejected_paired_lows:
            drop_indices.update(all_indices_by_low[low])
            rejected.append(f"conflict: remove_term + set_case/add_term for {low!r}")
            reason_codes.append("conflict")
            continue
        if add_idxs:
            if max(rm_idxs) < min(add_idxs):
                rm_terms = {validated[i].term for i in rm_idxs}
                add_terms = {validated[i].term for i in add_idxs}
                if rm_terms.isdisjoint(add_terms):
                    target_term = validated[add_idxs[-1]].term
                    drop_indices.update(rm_idxs)
                    drop_indices.update(add_idxs[:-1])
                    replace_with_set_case[add_idxs[-1]] = InlineHotwordOp(
                        op="set_case", term=target_term
                    )
                    reason_codes.append("folded_remove_add")
                    continue
            drop_indices.update(all_indices_by_low[low])
            rejected.append(f"conflict: remove_term + add_term for {low!r}")
            reason_codes.append("conflict")

    resolved: list[InlineHotwordOp] = []
    for i, op_obj in enumerate(validated):
        if i in drop_indices:
            continue
        resolved.append(replace_with_set_case.get(i, op_obj))

    # Step B (idempotent folding & deterministic ordering):
    # - Keep only the last set_case per term_low.
    # - Drop redundant add_term when set_case or add_alias targets the same term_low.
    # - Never fold set_case into add_alias; order set_case before add_alias for the same term_low.
    last_set_case_idx: dict[str, int] = {}
    alias_add_terms: set[str] = set()
    for i, op_obj in enumerate(resolved):
        low = op_obj.term.lower()
        if op_obj.op == "set_case":
            last_set_case_idx[low] = i
        elif op_obj.op == "add_alias":
            alias_add_terms.add(low)

    deduped: list[InlineHotwordOp] = []
    seen: set[tuple[str, str, str]] = set()
    for i, op_obj in enumerate(resolved):
        low = op_obj.term.lower()
        if op_obj.op == "set_case" and i != last_set_case_idx[low]:
            continue
        if op_obj.op == "add_term" and (low in last_set_case_idx or low in alias_add_terms):
            continue
        key = (op_obj.op, low, op_obj.alias.lower())
        if key not in seen:
            seen.add(key)
            deduped.append(op_obj)

    for low in last_set_case_idx:
        if low not in alias_add_terms:
            continue
        sc_pos = next(
            idx for idx, o in enumerate(deduped) if o.op == "set_case" and o.term.lower() == low
        )
        first_alias_pos = next(
            idx for idx, o in enumerate(deduped) if o.op == "add_alias" and o.term.lower() == low
        )
        if sc_pos > first_alias_pos:
            sc_op = deduped.pop(sc_pos)
            deduped.insert(first_alias_pos, sc_op)

    return tuple(deduped), tuple(rejected), cap_inline_hotword_reasons(reason_codes)


def _has_substantive_body(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def has_bare_inline_hotword_ops_payload(text: str, *, draft: str) -> bool:
    """Return True when ``text`` leaks a bare inline-hotword ops JSON payload without sentinel tags."""
    if not text or '"ops"' in (draft or "").lower() or '"v"' not in text or '"ops"' not in text:
        return False
    if not any(op in text.lower() for op in VALID_INLINE_HOTWORD_OPS):
        return False
    decoder, pos = json.JSONDecoder(), text.find("{")
    while pos != -1:
        try:
            obj, _ = decoder.raw_decode(text, pos)
        except ValueError:
            obj = None
        if isinstance(obj, Mapping) and "v" in obj and isinstance(obj.get("ops"), list) and any(
            isinstance(it, Mapping) and isinstance(it.get("op"), str) and it["op"].strip().lower() in VALID_INLINE_HOTWORD_OPS
            for it in obj["ops"]
        ):
            return True
        pos = text.find("{", pos + 1)
    return False


def _finalize_stripped_body(text: str, *, draft_low: str) -> str:
    cleaned = text
    if "<asr_draft_to_clean>" not in draft_low:
        cleaned = _EMPTY_DRAFT_SHELL_RE.sub("", cleaned)
    cleaned = _EMPTY_CODE_FENCE_RE.sub("", cleaned)
    return cleaned.strip()


def strip_and_parse_inline_hotwords(
    raw_output: str,
    *,
    draft: str,
    recent_utterances: Sequence[RecentUtterance] = (),
    redact_fn: Callable[[str], str] | None = None,
) -> InlineHotwordParseResult:
    """Strip all sentinel tags leniently and authorize ONLY a single strictly valid trailing block."""
    text = raw_output or ""
    draft_low = (draft or "").lower()

    # Never let protocol literals dictated in asr_draft turn into authorized dictionary writes;
    # preserve the speaker's dictated text intact (backfilling draft if model replaced everything with protocol).
    if "<avi_hotword_ops" in draft_low:
        has_marker = bool(_HOTWORD_OPS_ANY_MARKER_RE.search(text))
        clean_body = text.strip()
        if has_marker:
            stripped_literal, _ = _strip_hotword_protocol_raw(text)
            if not _has_substantive_body(stripped_literal):
                clean_body = (draft or "").strip()
        return InlineHotwordParseResult(
            kind="normal",
            clean_body=clean_body,
            ops=(),
            had_sentinel=has_marker,
            rejected_reasons=(),
            parse_error=("draft contains protocol tag literal" if has_marker else None),
            reason_codes=(("protocol_literal_in_draft",) if has_marker else ()),
        )

    open_markers = list(_HOTWORD_OPS_OPEN_MARKER_RE.finditer(text))
    close_markers = list(_HOTWORD_OPS_CLOSE_MARKER_RE.finditer(text))
    if not open_markers and not close_markers:
        return InlineHotwordParseResult(
            kind="normal",
            clean_body=text.strip(),
            ops=(),
            had_sentinel=False,
            rejected_reasons=(),
            parse_error=None,
            reason_codes=(),
        )

    def _reject(
        body: str,
        parse_error: str | None,
        rejected_reasons: tuple[str, ...] = (),
        reason_codes: tuple[str, ...] = (),
    ) -> InlineHotwordParseResult:
        # Anti-swallow: an anomalous or rejected sentinel must never replace user speech with
        # stray punctuation or protocol fragments; keep only substantive business prose.
        safe_body = body if _has_substantive_body(body) else ""
        return InlineHotwordParseResult(
            kind="normal",
            clean_body=safe_body,
            ops=(),
            had_sentinel=True,
            rejected_reasons=rejected_reasons,
            parse_error=parse_error,
            reason_codes=cap_inline_hotword_reasons(reason_codes),
        )

    # Strict authorization FIRST: require exact single <avi_hotword_ops> + single
    # </avi_hotword_ops[ \t]*> at end of output, with zero extra attributes, self-closing slashes,
    # suffix variants, or nested/duplicate markers. When matched, derive clean_body directly from
    # text[:strict_open[0].start()] so lenient cleanup / had_unclosed can never overwrite it.
    strict_open = list(_STRICT_HOTWORD_OPS_OPEN_RE.finditer(text))
    strict_close = list(_STRICT_HOTWORD_OPS_CLOSE_RE.finditer(text))
    has_strict_single_pair = (
        len(open_markers) == 1
        and len(close_markers) == 1
        and len(strict_open) == 1
        and len(strict_close) == 1
        and strict_open[0].end() <= strict_close[0].start()
    )
    if (
        "</asr_draft_to_clean" not in draft_low
        and has_strict_single_pair
        and not text[strict_close[0].end() :].strip()
    ):
        clean_body = _finalize_stripped_body(text[: strict_open[0].start()], draft_low=draft_low)
        raw_payload = text[strict_open[0].end() : strict_close[0].start()].strip()
        try:
            payload = json.loads(raw_payload)
        except ValueError as exc:
            return _reject(clean_body, f"invalid json: {exc}", reason_codes=("invalid_json",))

        if not isinstance(payload, Mapping):
            return _reject(clean_body, "payload must be a JSON object", reason_codes=("invalid_payload",))

        version = payload.get("v")
        if isinstance(version, bool) or version != 1:
            return _reject(
                clean_body,
                f"unsupported protocol version: {version!r}",
                reason_codes=("unsupported_version",),
            )

        raw_ops = payload.get("ops")
        if not isinstance(raw_ops, list) or not (1 <= len(raw_ops) <= MAX_INLINE_HOTWORD_OPS):
            return _reject(
                clean_body,
                f"ops must be a list of 1..{MAX_INLINE_HOTWORD_OPS} items",
                reason_codes=("invalid_ops_list",),
            )

        valid_ops, rejected_reasons, reason_codes = _validate_and_fold_ops(
            raw_ops,
            draft=draft,
            recent_utterances=recent_utterances,
            redact_fn=redact_fn,
        )

        # Only classify as pure_command when >= 1 valid op survived validation/grounding/redaction
        # AND no business body remains; zero valid ops always fall back to "normal" (never swallow).
        if not valid_ops:
            return _reject(
                clean_body,
                None,
                rejected_reasons=rejected_reasons,
                reason_codes=reason_codes,
            )
        kind = "pure_command" if not clean_body else "mixed"

        return InlineHotwordParseResult(
            kind=kind,
            clean_body=clean_body,
            ops=valid_ops,
            had_sentinel=True,
            rejected_reasons=rejected_reasons,
            parse_error=None,
            reason_codes=reason_codes,
        )

    # Fallback path (strict authorization did not match): leniently strip protocol blocks/tags
    # and never authorize ops. Any unclosed block clears clean_body so callers backfill asr_draft.
    stripped, had_unclosed = _strip_hotword_protocol_raw(text)
    fallback_body = "" if had_unclosed else _finalize_stripped_body(stripped, draft_low=draft_low)

    if "</asr_draft_to_clean" in draft_low:
        return _reject(
            fallback_body,
            "draft contains forged boundary tag",
            reason_codes=("forged_boundary_tag",),
        )
    if has_strict_single_pair:
        return _reject(
            fallback_body,
            "sentinel must appear at end of output",
            reason_codes=("non_trailing_sentinel",),
        )
    if (
        len(open_markers) > 1
        and len(strict_open) == len(open_markers)
        and len(close_markers) == len(open_markers)
    ):
        return _reject(
            fallback_body,
            "multiple sentinel blocks",
            reason_codes=("multiple_sentinels",),
        )
    if len(open_markers) == 1 and not close_markers:
        return _reject(
            fallback_body,
            "unclosed sentinel tag",
            reason_codes=("unclosed_sentinel",),
        )
    return _reject(
        fallback_body,
        "malformed sentinel tag",
        reason_codes=("malformed_sentinel",),
    )


# ---------------------------------------------------------------------------
# Synchronous single-lock atomic CAS application & bilingual HUD toast formatting
# ---------------------------------------------------------------------------


def _is_en_lang(lang: str | None) -> bool:
    raw = (lang or "").strip().lower()
    return raw == "en" or raw.startswith(("en-", "en_"))


def format_inline_hotwords_system_toast(
    kind: str,
    *,
    lang: str = "zh",
    dry_run: bool = False,
) -> str:
    """Format fixed bilingual zero-term system toast copy for inline hotwords."""
    en = _is_en_lang(lang)
    key = (kind or "").strip().lower()
    zh_msg, en_msg = _SYSTEM_TOAST_COPY.get(key, _SYSTEM_TOAST_COPY["not_applied"])
    body = en_msg if en else zh_msg
    if dry_run:
        return ("[Preview] " if en else "[预览] ") + body
    return body


@dataclass(frozen=True)
class InlineHotwordApplyResult:
    applied: bool
    changed: bool
    dry_run: bool
    added_terms: tuple[str, ...] = ()
    added_aliases: tuple[tuple[str, str], ...] = ()
    updated_cases: tuple[tuple[str, str], ...] = ()
    removed_terms: tuple[str, ...] = ()
    removed_aliases: tuple[tuple[str, str], ...] = ()
    noop_items: tuple[str, ...] = ()
    duplicate_items: tuple[str, ...] = ()
    case_unchanged_items: tuple[str, ...] = ()
    case_mismatch_items: tuple[str, ...] = ()
    not_found_items: tuple[str, ...] = ()
    protected_items: tuple[str, ...] = ()
    suppressed_items: tuple[str, ...] = ()
    suppress_error_items: tuple[str, ...] = ()
    conflict_items: tuple[str, ...] = ()
    max_aliases_items: tuple[str, ...] = ()
    entry_limit_items: tuple[str, ...] = ()
    other_skipped_items: tuple[str, ...] = ()
    skipped_reasons: tuple[str, ...] = ()
    toast_text: str = ""
    error: str | None = None
    reason_codes: tuple[str, ...] = ()


def _line_has_keep_comment(raw_line: str) -> bool:
    body, _ = hwe._split_line_body_and_eol(raw_line)
    m = hw._INLINE_COMMENT_RE.search(body.strip(" "))
    if m is None:
        return False
    return bool(_KEEP_COMMENT_RE.search(body.strip(" ")[m.start() :]))


def _is_term_protected(raw_lines: Sequence[str], term_low: str, entry: hw.HotwordEntry) -> bool:
    if entry.pinned:
        return True
    for raw_line in raw_lines:
        parsed = hwe._parse_valid_edit_line(raw_line)
        if parsed is not None and parsed[0].lower() == term_low:
            if parsed[2] or _line_has_keep_comment(raw_line):
                return True
    return False


def _read_personal_snapshot(
    target: Path,
) -> tuple[bytes | None, str, bool, str, hw.HotwordsTable, dict[str, tuple[str, ...]]]:
    st = hwe._inspect_writable_target(target)
    if st is None:
        return None, "", False, "\n", hw.HotwordsTable(path=target, exists=False), {}

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    binary = getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(target), os.O_RDONLY | nofollow | binary)
    except OSError as exc:
        raise ConfigError(f"cannot open hotwords file {target}: {exc}") from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):  # pragma: no cover - pre-checked by _inspect_writable_target
            raise ConfigError(f"unsafe hotwords target (not a regular file): {target}")
        raw_bytes = hw._read_bounded_fd(fd, hw.HOTWORDS_MAX_BYTES + 1)
    finally:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - defensive close cleanup
            pass

    if len(raw_bytes) > hw.HOTWORDS_MAX_BYTES:
        raise ConfigError(
            f"hotwords file {target} exceeds the {hw.HOTWORDS_MAX_BYTES // 1024} KiB edit limit"
        )
    try:
        text, has_bom = hw._decode_hotwords_bytes(target, raw_bytes)
    except hw._BadHotwordsEncodingError as exc:
        raise ConfigError(str(exc)) from None

    raw_lines = hw._split_physical_lines(text, keepends=True)
    eol = hwe._detect_eol(raw_lines)
    table, raw_alias_owners = hw._parse_hotwords_core(text, path=target, exists=True)
    if table.conflict_lines:
        raise ConfigError(
            f"hotwords file {target} contains unresolved git conflict block at line {table.conflict_lines[0]}"
        )
    if table.entry_limit_exceeded:
        raise ConfigError(
            f"hotwords file {target} exceeds the {hw.HOTWORDS_MAX_ENTRIES} entry edit limit"
        )
    return raw_bytes, text, has_bom, eol, table, raw_alias_owners


def _insert_line_at_tier_top(
    raw_lines: list[str],
    line_body: str,
    *,
    eol: str,
    target_tier: int,
    existing_entries: Mapping[str, hw.HotwordEntry],
) -> None:
    insert_idx = hwe._find_tier_insert_index(
        raw_lines,
        target_tier=target_tier,
        existing_entries=existing_entries,
        pin_only_lows=set(),
    )
    if insert_idx is not None:
        raw_lines[insert_idx:insert_idx] = [f"{line_body}{eol}"]
        return
    if raw_lines and not raw_lines[-1].endswith("\n"):
        raw_lines[-1] = raw_lines[-1] + eol
    raw_lines.append(f"{line_body}{eol}")


def _suppress_table_unreliable(suppress_table: hw.SuppressTable) -> bool:
    return bool(
        suppress_table.has_read_error
        or suppress_table.conflict_lines
        or suppress_table.size_limit_exceeded
        or suppress_table.entry_limit_exceeded
    )


@dataclass(frozen=True)
class _OpsApplyOutcome:
    lines: list[str]
    added_terms: tuple[str, ...]
    added_aliases: tuple[tuple[str, str], ...]
    removed_terms: tuple[str, ...]
    removed_aliases: tuple[tuple[str, str], ...]
    noop_items: tuple[str, ...]
    skipped_reasons: tuple[str, ...]
    protected_items: tuple[str, ...]
    suppressed_items: tuple[str, ...]
    suppress_error_items: tuple[str, ...]
    other_skipped_items: tuple[str, ...]
    reason_codes: tuple[str, ...] = ()
    updated_cases: tuple[tuple[str, str], ...] = ()
    duplicate_items: tuple[str, ...] = ()
    case_unchanged_items: tuple[str, ...] = ()
    case_mismatch_items: tuple[str, ...] = ()
    not_found_items: tuple[str, ...] = ()
    conflict_items: tuple[str, ...] = ()
    max_aliases_items: tuple[str, ...] = ()
    entry_limit_items: tuple[str, ...] = ()

    @property
    def has_mutation(self) -> bool:
        return bool(
            self.added_terms
            or self.added_aliases
            or self.updated_cases
            or self.removed_terms
            or self.removed_aliases
        )


def _dedupe_toast_items(items: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _render_toast_segment(
    label: str,
    items: Sequence[str],
    *,
    colon: str,
    item_sep: str,
    shown: int,
) -> str:
    n = len(items)
    head = item_sep.join(items[:shown])
    if shown < n:
        return f"{label}{colon}{head} +{n - shown}"
    return f"{label}{colon}{head}"


def _chop_toast_text(text: str, budget: int) -> str:
    cut = text[: budget - 1]
    for conn in (" <- ", " <-", " <", " +", "→"):
        if cut.endswith(conn):
            cut = cut[: -len(conn)]
            break
    return cut.rstrip(_TOAST_TRUNC_RSTRIP_CHARS + "<→") + "…"


def _format_apply_toast(
    *,
    dry_run: bool,
    added_terms: Sequence[str],
    added_aliases: Sequence[tuple[str, str]],
    removed_terms: Sequence[str],
    removed_aliases: Sequence[tuple[str, str]],
    noop_items: Sequence[str],
    protected_items: Sequence[str],
    suppressed_items: Sequence[str],
    other_skipped_items: Sequence[str],
    suppress_error_items: Sequence[str] = (),
    updated_cases: Sequence[tuple[str, str]] = (),
    duplicate_items: Sequence[str] = (),
    case_unchanged_items: Sequence[str] = (),
    case_mismatch_items: Sequence[str] = (),
    not_found_items: Sequence[str] = (),
    conflict_items: Sequence[str] = (),
    max_aliases_items: Sequence[str] = (),
    entry_limit_items: Sequence[str] = (),
    lang: str = "zh",
) -> str:
    en = _is_en_lang(lang)
    colon = ": " if en else "："
    item_sep = ", " if en else "、"
    seg_sep = "; " if en else "；"
    prefix = ("[Preview] " if en else "[预览] ") if dry_run else ""
    budget = _MAX_TOAST_CHARS_EN if en else _MAX_TOAST_CHARS_ZH

    # Each segment is (label, display_items, compact_items_or_none, is_mutation)
    segments: list[tuple[str, list[str], list[str] | None, bool]] = []

    def _add_seg(
        label: str,
        raw_items: Sequence[str],
        *,
        compact: Sequence[str] | None = None,
        is_mutation: bool = False,
    ) -> None:
        deduped = _dedupe_toast_items(raw_items)
        if not deduped:
            return
        if compact is not None:
            compact_list = _dedupe_toast_items(compact)
            segments.append((label, deduped, compact_list, is_mutation))
        else:
            segments.append((label, deduped, None, is_mutation))

    added_labels = [*added_terms, *(f"{t} <- {a}" for t, a in added_aliases)]
    _add_seg(
        ("Will add to hotwords" if dry_run else "Added to hotwords")
        if en
        else ("将加入热词" if dry_run else "已加入热词"),
        added_labels,
        is_mutation=True,
    )
    if updated_cases:
        case_labels = [f"{old}→{new}" for old, new in updated_cases]
        case_compact = [f"→{new}" for _, new in updated_cases]
        _add_seg(
            ("Will update case" if dry_run else "Updated case")
            if en
            else ("将改大小写" if dry_run else "已改大小写"),
            case_labels,
            compact=case_compact,
            is_mutation=True,
        )
    _add_seg(
        ("Will remove from hotwords" if dry_run else "Removed from hotwords")
        if en
        else ("将删除热词" if dry_run else "已删除热词"),
        removed_terms,
        is_mutation=True,
    )
    if removed_aliases:
        al_labels = [f"{t} <- {a}" for t, a in removed_aliases]
        if en:
            al_noun = "alias" if len(al_labels) == 1 else "aliases"
            al_lbl = f"Will remove {al_noun}" if dry_run else f"Removed {al_noun}"
        else:
            al_lbl = "将移除别名" if dry_run else "已移除别名"
        _add_seg(al_lbl, al_labels, is_mutation=True)

    _add_seg("Protected (!/#keep)" if en else "受保护未删(!/#keep)", protected_items)
    _add_seg("Blocked by suppress.txt" if en else "已屏蔽未加入", suppressed_items)
    _add_seg("Suppress file error, skipped" if en else "屏蔽表异常未加入", suppress_error_items)
    _add_seg("Conflict, skipped" if en else "别名/词条冲突未改", conflict_items)
    _add_seg("Max aliases (5) reached" if en else "别名已达上限(5)", max_aliases_items)
    _add_seg("Hotwords limit reached" if en else "词库已达上限", entry_limit_items)
    _add_seg("Skipped" if en else "已跳过", other_skipped_items)
    _add_seg("Not in hotwords" if en else "词库未找到", not_found_items)

    if not segments:
        _add_seg("Case unchanged" if en else "大小写未变", case_unchanged_items)
        _add_seg(
            "Already in hotwords (case kept)" if en else "已在词库中(大小写未改)",
            case_mismatch_items,
        )
        eff_dups = (
            duplicate_items
            if (duplicate_items or case_unchanged_items or case_mismatch_items or not_found_items)
            else noop_items
        )
        _add_seg("Already in hotwords" if en else "已在词库中", eff_dups)

    if not segments:
        return ""

    cur_items = [list(s[1]) for s in segments]
    counts = [len(it) for it in cur_items]

    def _render_all() -> str:
        return prefix + seg_sep.join(
            _render_toast_segment(
                segments[i][0],
                cur_items[i],
                colon=colon,
                item_sep=item_sep,
                shown=counts[i],
            )
            for i in range(len(segments))
        )

    text = _render_all()
    if len(text) <= budget:
        return text

    # Prefer preserving target new spelling on set_case (→new) before trimming items or chars.
    compacted_case = False
    for i, seg in enumerate(segments):
        if seg[2] is not None:
            cur_items[i] = list(seg[2])
            counts[i] = len(cur_items[i])
            compacted_case = True
    if compacted_case:
        text = _render_all()
        if len(text) <= budget:
            return text

    # Item-level folding (+N) on multi-item segments before hard character truncation.
    while len(text) > budget:
        shrinkable = [i for i, c in enumerate(counts) if c > 1]
        if not shrinkable:
            break
        bulkiest = max(
            shrinkable,
            key=lambda i: len(
                _render_toast_segment(
                    segments[i][0],
                    cur_items[i],
                    colon=colon,
                    item_sep=item_sep,
                    shown=counts[i],
                )
            ),
        )
        counts[bulkiest] -= 1
        text = _render_all()
        if len(text) <= budget:
            return text

    dropped_mutation = False

    def _with_dropped_ellipsis(s: str) -> str:
        if not dropped_mutation:
            return s
        if len(s) < budget:
            return s + "…"
        return _chop_toast_text(s, budget)

    # Drop trailing lower-priority segments whole rather than chopping mid-separator/mid-label,
    # keeping updated_cases (→new) protected when paired with an oversized leading add segment.
    # Retain a trailing ellipsis whenever an executed mutation segment (e.g. removals) was dropped.
    while len(segments) > 1 and len(text) > budget:
        if len(segments) == 2 and segments[1][2] is not None:
            case_seg = _render_toast_segment(
                segments[1][0], cur_items[1], colon=colon, item_sep=item_sep, shown=counts[1]
            )
            tail = "…" if dropped_mutation else ""
            rem = budget - len(prefix) - len(seg_sep) - len(case_seg) - len(tail)
            if rem >= len(segments[0][0]) + len(colon) + 4:
                first_seg = _render_toast_segment(
                    segments[0][0], cur_items[0], colon=colon, item_sep=item_sep, shown=counts[0]
                )
                return f"{prefix}{_chop_toast_text(first_seg, rem)}{seg_sep}{case_seg}{tail}"
            segments = [segments[1]]
            cur_items = [cur_items[1]]
            counts = [counts[1]]
            text = _render_all()
            if len(text) <= budget:
                return _with_dropped_ellipsis(text)
            break
        popped = segments.pop()
        if popped[3]:
            dropped_mutation = True
        cur_items.pop()
        counts.pop()
        text = _render_all()
        if len(text) <= budget:
            return _with_dropped_ellipsis(text)

    if (
        len(segments) == 1
        and segments[0][2] is not None
        and counts[0] < len(cur_items[0])
    ):
        no_more = f"{prefix}{segments[0][0]}{colon}{cur_items[0][0]}"
        if len(no_more) <= budget:
            return _with_dropped_ellipsis(no_more)

    return _chop_toast_text(text, budget)


def format_inline_hotwords_toast(
    res: InlineHotwordApplyResult,
    lang: str = "zh",
) -> str:
    """Pure bilingual HUD/stderr toast renderer for a structured ``InlineHotwordApplyResult``."""
    if "secret_blocked" in res.reason_codes or SECRET_REJECTED_REASON in res.skipped_reasons:
        return format_inline_hotwords_system_toast(
            "secret_blocked", lang=lang, dry_run=res.dry_run
        )
    if "lock_busy" in res.reason_codes or LOCK_BUSY_SKIPPED_REASON in res.skipped_reasons:
        return format_inline_hotwords_system_toast(
            "lock_busy", lang=lang, dry_run=res.dry_run
        )
    if "write_error" in res.reason_codes:
        return format_inline_hotwords_system_toast(
            "write_error", lang=lang, dry_run=res.dry_run
        )
    rendered = _format_apply_toast(
        dry_run=res.dry_run,
        added_terms=res.added_terms,
        added_aliases=res.added_aliases,
        updated_cases=res.updated_cases,
        removed_terms=res.removed_terms,
        removed_aliases=res.removed_aliases,
        noop_items=res.noop_items,
        protected_items=res.protected_items,
        suppressed_items=res.suppressed_items,
        suppress_error_items=res.suppress_error_items,
        conflict_items=res.conflict_items,
        max_aliases_items=res.max_aliases_items,
        entry_limit_items=res.entry_limit_items,
        other_skipped_items=res.other_skipped_items,
        not_found_items=res.not_found_items,
        duplicate_items=res.duplicate_items,
        case_unchanged_items=res.case_unchanged_items,
        case_mismatch_items=res.case_mismatch_items,
        lang=lang,
    )
    if rendered:
        return rendered
    if "conflict" in res.reason_codes:
        return format_inline_hotwords_system_toast(
            "conflict_rejected", lang=lang, dry_run=res.dry_run
        )
    if "ungrounded" in res.reason_codes:
        return format_inline_hotwords_system_toast(
            "ungrounded_rejected", lang=lang, dry_run=res.dry_run
        )
    if "short_ascii_alias" in res.reason_codes:
        return format_inline_hotwords_system_toast(
            "short_ascii_alias_rejected", lang=lang, dry_run=res.dry_run
        )
    if res.error:
        return format_inline_hotwords_system_toast(
            "write_error", lang=lang, dry_run=res.dry_run
        )
    return ""


def _apply_ops_in_memory(
    raw_lines: list[str],
    *,
    eol: str,
    table: hw.HotwordsTable,
    raw_alias_owners: dict[str, tuple[str, ...]],
    suppress_table: hw.SuppressTable,
    ops: Sequence[InlineHotwordOp],
) -> _OpsApplyOutcome:
    lines = list(raw_lines)
    cur_table = table
    cur_alias_owners = raw_alias_owners
    suppress_unreliable = _suppress_table_unreliable(suppress_table)

    added_terms: list[str] = []
    added_aliases: list[tuple[str, str]] = []
    updated_cases: list[tuple[str, str]] = []
    removed_terms: list[str] = []
    removed_aliases: list[tuple[str, str]] = []
    duplicate_items: list[str] = []
    case_unchanged_items: list[str] = []
    case_mismatch_items: list[str] = []
    not_found_items: list[str] = []
    skipped_reasons: list[str] = []
    reason_codes: list[str] = []
    protected_items: list[str] = []
    suppressed_items: list[str] = []
    suppress_error_items: list[str] = []
    conflict_items: list[str] = []
    max_aliases_items: list[str] = []
    entry_limit_items: list[str] = []
    other_skipped_items: list[str] = []

    def _refresh_state() -> None:
        nonlocal cur_table, cur_alias_owners
        cur_table, cur_alias_owners = hw._parse_hotwords_core(
            "".join(lines), path=cur_table.path, exists=True
        )

    for op_item in ops:
        op_name = (op_item.op or "").strip().lower()
        if op_name not in VALID_INLINE_HOTWORD_OPS:
            skipped_reasons.append(f"invalid_op:{op_item.op}")
            reason_codes.append("invalid_op")
            other_skipped_items.append(op_item.term or op_item.op)
            continue
        try:
            term = hw.validate_hotword_term(op_item.term)
        except ValueError:
            skipped_reasons.append(f"invalid_term:{op_item.term}")
            reason_codes.append("invalid_term")
            other_skipped_items.append(op_item.term or "?")
            continue
        term_low = term.lower()
        existing_entries = {e.term.lower(): e for e in cur_table.entries}

        if op_name == "set_case":
            if (op_item.alias or "").strip():
                skipped_reasons.append(f"invalid_alias:{op_item.alias}")
                reason_codes.append("invalid_alias")
                other_skipped_items.append(term)
                continue
            existing = existing_entries.get(term_low)
            if existing is not None:
                old_term = existing.term
                first_changed_old = ""
                out_lines: list[str] = []
                any_line_changed = False
                for raw_line in lines:
                    parsed = hwe._parse_valid_edit_line(raw_line)
                    if parsed is not None and parsed[0].lower() == term_low and parsed[0] != term:
                        rewritten = hwe._replace_term_case_in_place(raw_line, term)
                        if rewritten != raw_line:
                            any_line_changed = True
                            if not first_changed_old:
                                first_changed_old = parsed[0]
                        out_lines.append(rewritten)
                    else:
                        out_lines.append(raw_line)
                if not any_line_changed:
                    case_unchanged_items.append(existing.term)
                    reason_codes.append("duplicate")
                    continue
                lines = out_lines
                display_old = old_term if old_term != term else first_changed_old
                updated_cases.append((display_old, term))
                _refresh_state()
                continue

            if suppress_unreliable:
                skipped_reasons.append(f"suppress_unreadable:{term}")
                reason_codes.append("suppress_unreadable")
                suppress_error_items.append(term)
                continue
            if suppress_table.is_whole_suppressed(term):
                skipped_reasons.append(f"suppressed_term:{term}")
                reason_codes.append("suppressed")
                suppressed_items.append(term)
                continue
            owners = cur_alias_owners.get(term_low)
            if owners and any(o.lower() != term_low for o in owners):
                skipped_reasons.append(f"conflict_with_alias:{term}")
                reason_codes.append("conflict")
                conflict_items.append(term)
                continue
            if len(existing_entries) + 1 > hw.HOTWORDS_MAX_ENTRIES:
                skipped_reasons.append(f"entry_limit:{term}")
                reason_codes.append("entry_limit")
                entry_limit_items.append(term)
                continue
            _insert_line_at_tier_top(
                lines,
                hw.HotwordEntry(term=term, pinned=False).format_line(),
                eol=eol,
                target_tier=2,
                existing_entries=existing_entries,
            )
            added_terms.append(term)
            _refresh_state()
            continue

        if op_name == "add_term":
            if suppress_unreliable:
                skipped_reasons.append(f"suppress_unreadable:{term}")
                reason_codes.append("suppress_unreadable")
                suppress_error_items.append(term)
                continue
            if suppress_table.is_whole_suppressed(term):
                skipped_reasons.append(f"suppressed_term:{term}")
                reason_codes.append("suppressed")
                suppressed_items.append(term)
                continue
            owners = cur_alias_owners.get(term_low)
            if owners and any(o.lower() != term_low for o in owners):
                skipped_reasons.append(f"conflict_with_alias:{term}")
                reason_codes.append("conflict")
                conflict_items.append(term)
                continue
            existing = existing_entries.get(term_low)
            if existing is not None:
                if existing.term != term:
                    case_mismatch_items.append(existing.term)
                else:
                    duplicate_items.append(existing.term)
                reason_codes.append("duplicate")
                continue
            if len(existing_entries) + 1 > hw.HOTWORDS_MAX_ENTRIES:
                skipped_reasons.append(f"entry_limit:{term}")
                reason_codes.append("entry_limit")
                entry_limit_items.append(term)
                continue
            _insert_line_at_tier_top(
                lines,
                hw.HotwordEntry(term=term, pinned=False).format_line(),
                eol=eol,
                target_tier=2,
                existing_entries=existing_entries,
            )
            added_terms.append(term)
            _refresh_state()
            continue

        if op_name == "add_alias":
            try:
                alias = hw.validate_hotword_alias(op_item.alias)
            except ValueError:
                skipped_reasons.append(f"invalid_alias:{op_item.alias}")
                reason_codes.append("invalid_alias")
                other_skipped_items.append(f"{term} <- {op_item.alias}")
                continue
            al_low = alias.lower()
            if al_low == term_low:
                skipped_reasons.append(f"self_alias:{term}")
                reason_codes.append("self_alias")
                other_skipped_items.append(term)
                continue
            if hw.is_short_ascii_hotword_alias(alias):
                skipped_reasons.append(f"short_ascii_alias:{term}")
                reason_codes.append("short_ascii_alias")
                other_skipped_items.append(f"{term} <- {alias}")
                continue
            if suppress_unreliable:
                skipped_reasons.append(f"suppress_unreadable:{term}")
                reason_codes.append("suppress_unreadable")
                suppress_error_items.append(f"{term} <- {alias}")
                continue
            if suppress_table.is_whole_suppressed(term):
                skipped_reasons.append(f"suppressed_term:{term}")
                reason_codes.append("suppressed")
                suppressed_items.append(term)
                continue
            if suppress_table.is_alias_suppressed(term, alias):
                skipped_reasons.append(f"suppressed_alias:{term}<-{alias}")
                reason_codes.append("suppressed")
                suppressed_items.append(f"{term} <- {alias}")
                continue
            term_owners = cur_alias_owners.get(term_low)
            if term_owners and any(o.lower() != term_low for o in term_owners):
                skipped_reasons.append(f"conflict_with_alias:{term}")
                reason_codes.append("conflict")
                conflict_items.append(term)
                continue
            if al_low in existing_entries and al_low != term_low:
                skipped_reasons.append(f"conflict_with_canonical:{alias}")
                reason_codes.append("conflict")
                conflict_items.append(f"{term} <- {alias}")
                continue
            al_owners = cur_alias_owners.get(al_low)
            if al_owners and any(o.lower() != term_low for o in al_owners):
                skipped_reasons.append(f"conflict_with_other_alias:{alias}")
                reason_codes.append("conflict")
                conflict_items.append(f"{term} <- {alias}")
                continue

            existing = existing_entries.get(term_low)
            if existing is not None:
                existing_raw_al_lows = hwe._collect_raw_aliases_for_term(lines, term_low)
                if al_low in existing_raw_al_lows:
                    duplicate_items.append(f"{existing.term} <- {alias}")
                    reason_codes.append("duplicate")
                    continue
                if len(existing_raw_al_lows) + 1 > hw.MAX_HOTWORD_ALIASES:
                    skipped_reasons.append(f"max_aliases:{existing.term}")
                    reason_codes.append("max_aliases")
                    max_aliases_items.append(existing.term)
                    continue
                lines = hwe._update_entry_lines_flat(
                    lines, alias_append_by_low={term_low: ((alias,), False)}
                )
                added_aliases.append((existing.term, alias))
                _refresh_state()
                continue

            if len(existing_entries) + 1 > hw.HOTWORDS_MAX_ENTRIES:
                skipped_reasons.append(f"entry_limit:{term}")
                reason_codes.append("entry_limit")
                entry_limit_items.append(term)
                continue
            _insert_line_at_tier_top(
                lines,
                hw.HotwordEntry(term=term, aliases=(alias,), pinned=False).format_line(),
                eol=eol,
                target_tier=1,
                existing_entries=existing_entries,
            )
            added_aliases.append((term, alias))
            _refresh_state()
            continue

        if op_name == "remove_term":
            existing = existing_entries.get(term_low)
            if existing is None:
                not_found_items.append(term)
                reason_codes.append("not_found")
                continue
            if _is_term_protected(lines, term_low, existing):
                skipped_reasons.append(f"protected:{existing.term}")
                reason_codes.append("protected")
                protected_items.append(existing.term)
                continue
            kept_lines: list[str] = []
            for raw_line in lines:
                parsed = hwe._parse_valid_edit_line(raw_line)
                if parsed is not None and parsed[0].lower() == term_low:
                    continue
                kept_lines.append(raw_line)
            lines = kept_lines
            removed_terms.append(existing.term)
            _refresh_state()
            continue

        # op_name == "remove_alias"
        try:
            alias = hw.validate_hotword_alias(op_item.alias)
        except ValueError:
            skipped_reasons.append(f"invalid_alias:{op_item.alias}")
            reason_codes.append("invalid_alias")
            other_skipped_items.append(f"{term} <- {op_item.alias}")
            continue
        al_low = alias.lower()
        out_lines: list[str] = []
        found_canon = ""
        removed_display = ""
        for raw_line in lines:
            parsed_raw = hwe._parse_edit_line_raw_parts(raw_line)
            if parsed_raw is not None and parsed_raw[0].lower() == term_low:
                canon_term, line_raw_aliases, line_pinned = parsed_raw
                found_canon = found_canon or canon_term
                kept_als = [a for a in line_raw_aliases if a.strip().lower() != al_low]
                if len(kept_als) < len(line_raw_aliases):
                    if not removed_display:
                        removed_display = next(
                            a.strip() for a in line_raw_aliases if a.strip().lower() == al_low
                        )
                    rewritten = hwe._rewrite_raw_line_with_entry(
                        raw_line,
                        hw.HotwordEntry(
                            term=canon_term,
                            aliases=tuple(kept_als),
                            pinned=line_pinned,
                        ),
                    )
                    out_lines.append(rewritten)
                    continue
            out_lines.append(raw_line)
        if removed_display:
            lines = out_lines
            removed_aliases.append((found_canon or term, removed_display))
            _refresh_state()
        else:
            not_found_items.append(f"{found_canon or term} <- {alias}")
            reason_codes.append("not_found")

    noop_items = [*duplicate_items, *case_unchanged_items, *case_mismatch_items]
    return _OpsApplyOutcome(
        lines=lines,
        added_terms=tuple(added_terms),
        added_aliases=tuple(added_aliases),
        removed_terms=tuple(removed_terms),
        removed_aliases=tuple(removed_aliases),
        noop_items=tuple(noop_items),
        skipped_reasons=tuple(skipped_reasons),
        protected_items=tuple(protected_items),
        suppressed_items=tuple(suppressed_items),
        suppress_error_items=tuple(suppress_error_items),
        other_skipped_items=tuple(other_skipped_items),
        reason_codes=cap_inline_hotword_reasons(reason_codes),
        updated_cases=tuple(updated_cases),
        duplicate_items=tuple(duplicate_items),
        case_unchanged_items=tuple(case_unchanged_items),
        case_mismatch_items=tuple(case_mismatch_items),
        not_found_items=tuple(not_found_items),
        conflict_items=tuple(conflict_items),
        max_aliases_items=tuple(max_aliases_items),
        entry_limit_items=tuple(entry_limit_items),
    )


def _plan_inline_hotword_ops(
    personal_path: Path,
    suppress_path: Path,
    ops: Sequence[InlineHotwordOp],
    *,
    env: Mapping[str, str] | None,
) -> tuple[bytes | None, bool, _OpsApplyOutcome]:
    suppress_table = hw.load_suppress_table(suppress_path, env=env)
    existing_bytes, existing_text, has_bom, eol, table, raw_alias_owners = (
        _read_personal_snapshot(personal_path)
    )
    raw_lines = hw._split_physical_lines(existing_text, keepends=True) if existing_text else []
    outcome = _apply_ops_in_memory(
        raw_lines,
        eol=eol,
        table=table,
        raw_alias_owners=raw_alias_owners,
        suppress_table=suppress_table,
        ops=ops,
    )
    return existing_bytes, has_bom, outcome


def apply_inline_hotword_ops(
    app_dir: Path,
    ops: Sequence[InlineHotwordOp],
    *,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    redact_fn: Callable[[str], str] | None = None,
    lock_timeout_sec: float | None = INLINE_HOTWORDS_LOCK_TIMEOUT_SEC,
    lang: str = "zh",
) -> InlineHotwordApplyResult:
    """Apply validated inline hotword ops to ``<app_dir>/hotwords/personal.txt`` atomically.

    - Rejects the entire batch with a generic toast if any op field triggers ``redact_fn``.
    - Reads ``suppress.txt`` read-only inside ``hotwords_edit_lock`` (fail-closed for adds on read error).
    - Protects ``!`` pinned and ``# keep`` entries against ``remove_term`` (allows ``remove_alias``).
    - Uses ``hotwords_edit_lock`` + exact byte CAS (``replace_hotwords_file_if_unchanged``);
      skips disk write completely on no-op (zero Block 0 cache churn) and when ``dry_run=True``.
    """
    if not ops:
        return InlineHotwordApplyResult(
            applied=False,
            changed=False,
            dry_run=dry_run,
            toast_text="",
            error=None,
        )

    eff_redact = redact_fn if redact_fn is not None else (lambda s: redact_secrets(s, env))
    for op_item in ops:
        if (
            _contains_secret(op_item.term, eff_redact)
            or _contains_secret(op_item.term.strip(), eff_redact)
            or _contains_secret(op_item.alias, eff_redact)
            or _contains_secret(op_item.alias.strip(), eff_redact)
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

    base_dir = Path(app_dir)
    personal_path = base_dir / "hotwords" / "personal.txt"
    suppress_path = base_dir / "hotwords" / "suppress.txt"

    try:
        written = False
        if dry_run:
            _existing_bytes, _has_bom, outcome = _plan_inline_hotword_ops(
                personal_path, suppress_path, ops, env=env
            )
        else:
            with hwe.hotwords_edit_lock(
                personal_path, env=env, timeout=lock_timeout_sec
            ):
                existing_bytes, has_bom, outcome = _plan_inline_hotword_ops(
                    personal_path, suppress_path, ops, env=env
                )
                if outcome.has_mutation:
                    new_full_text = ("\ufeff" if has_bom else "") + "".join(outcome.lines)
                    if new_full_text.encode("utf-8") != existing_bytes:
                        written = hwe.replace_hotwords_file_if_unchanged(
                            personal_path,
                            existing_bytes,
                            new_full_text,
                            env=env,
                            already_locked=True,
                        )

        toast = _format_apply_toast(
            dry_run=dry_run,
            added_terms=outcome.added_terms,
            added_aliases=outcome.added_aliases,
            updated_cases=outcome.updated_cases,
            removed_terms=outcome.removed_terms,
            removed_aliases=outcome.removed_aliases,
            noop_items=outcome.noop_items,
            protected_items=outcome.protected_items,
            suppressed_items=outcome.suppressed_items,
            suppress_error_items=outcome.suppress_error_items,
            conflict_items=outcome.conflict_items,
            max_aliases_items=outcome.max_aliases_items,
            entry_limit_items=outcome.entry_limit_items,
            other_skipped_items=outcome.other_skipped_items,
            not_found_items=outcome.not_found_items,
            duplicate_items=outcome.duplicate_items,
            case_unchanged_items=outcome.case_unchanged_items,
            case_mismatch_items=outcome.case_mismatch_items,
            lang=lang,
        )
        return InlineHotwordApplyResult(
            applied=written,
            changed=written,
            dry_run=dry_run,
            added_terms=outcome.added_terms,
            added_aliases=outcome.added_aliases,
            updated_cases=outcome.updated_cases,
            removed_terms=outcome.removed_terms,
            removed_aliases=outcome.removed_aliases,
            noop_items=outcome.noop_items,
            duplicate_items=outcome.duplicate_items,
            case_unchanged_items=outcome.case_unchanged_items,
            case_mismatch_items=outcome.case_mismatch_items,
            not_found_items=outcome.not_found_items,
            protected_items=outcome.protected_items,
            suppressed_items=outcome.suppressed_items,
            suppress_error_items=outcome.suppress_error_items,
            conflict_items=outcome.conflict_items,
            max_aliases_items=outcome.max_aliases_items,
            entry_limit_items=outcome.entry_limit_items,
            other_skipped_items=outcome.other_skipped_items,
            skipped_reasons=outcome.skipped_reasons,
            toast_text=toast,
            error=None,
            reason_codes=outcome.reason_codes,
        )
    except hwe.LockBusyError:
        return InlineHotwordApplyResult(
            applied=False,
            changed=False,
            dry_run=dry_run,
            skipped_reasons=(LOCK_BUSY_SKIPPED_REASON,),
            toast_text=format_inline_hotwords_system_toast(
                "lock_busy", lang=lang, dry_run=dry_run
            ),
            error="hotwords edit lock busy",
            reason_codes=("lock_busy",),
        )
    except (ConfigError, OSError) as exc:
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
