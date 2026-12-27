"""Flat personal ASR hotwords data model, parser, suppress rules, validation, and stat-validated loader cache."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
import sys
import threading
from typing import Any, Mapping, Sequence
import unicodedata

from . import _os_compat
from .config import (
    ConfigError,
    ensure_app_dir,
    expand_user_path,
    resolve_app_home_dir,
)

MAX_HOTWORD_ALIASES: int = 5
MAX_HOTWORD_TERM_CHARS: int = 48
MIN_HOTWORD_ALIAS_CHARS: int = 2
MAX_HOTWORD_ALIAS_CHARS: int = 24
HOTWORDS_MAX_BYTES: int = 256 * 1024
HOTWORDS_MAX_ENTRIES: int = 2000
SUPPRESS_MAX_RULES: int = 2000

DEFAULT_PERSONAL_HOTWORDS_TERMS: tuple[str, ...] = (
    "Claude Code",
    "Codex",
    "Antigravity",
    "OpenAI",
    "ChatGPT",
    "Gemini",
    "DeepSeek",
    "GitHub",
    "WSL2",
    "tmux",
    "Ghostty",
    "subagent",
    "worktree",
    "macOS",
    "Python",
    "TypeScript",
    "Docker",
    "SSH",
)

DEFAULT_PERSONAL_HOTWORDS_TEMPLATE: str = (
    "# agent-voice-input personal hotwords (UTF-8, one term per line)\n"
    "# Priority: !pinned terms first, then terms with aliases (Term <- mishearing1, mishearing2),\n"
    "# then remaining terms in top-to-bottom file order.\n"
    "# Add your own project names, people, and jargon above this block so they take higher priority.\n"
    '# Voice tip: during Stage 2 dictation, say "add <term> to hotwords" or "change <term> to lowercase in hotwords" to update this file directly.\n'
    "#\n"
    "# Starter AI / Agent / developer terms (visible & optional — edit or delete freely):\n"
    + "\n".join(DEFAULT_PERSONAL_HOTWORDS_TERMS)
    + "\n"
)

_ALIAS_SEPARATOR = "<-"
_ALIAS_SPLIT_RE = re.compile(r"[,，]")
_XML_BRACKET_RE = re.compile(r"[<>]")
_CJK_SENTENCE_PUNCT_RE = re.compile(r"[。！？；]")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_UNICODE_LINE_SEPS = frozenset({"\x85", "\u2028", "\u2029"})
_INLINE_COMMENT_RE = re.compile(r"[ \t]+#")
_SECTION_HEADER_RE = re.compile(r"^\[([^\[\]]+)\]$")
_CONFLICT_MARKER_RE = re.compile(r"^(<{7}|\|{7}|={7}|>{7})(?:\s|$)")

_HOTWORDS_CACHE_LOCK = threading.Lock()
_HOTWORDS_CACHE: dict[str, tuple[tuple[int, int, int, int, int], HotwordsTable]] = {}
_HOTWORDS_BAD_ENCODING_WARNED: dict[str, tuple[int, int, int, int, int]] = {}
_HOTWORDS_CACHE_MAX = 32


def normalize_hotword_key(text: str) -> str:
    """Return canonical NFC-normalized, trimmed, lowercased matching key for hotword terms/aliases."""
    return unicodedata.normalize("NFC", text).strip().lower()


def _format_entry_term(term: str, *, pinned: bool = False) -> str:
    escaped = f"\\{term}" if term.startswith("!") else term
    return f"!{escaped}" if pinned else escaped


@dataclass(frozen=True)
class HotwordEntry:
    term: str
    aliases: tuple[str, ...] = ()
    pinned: bool = False

    def format_line(self) -> str:
        head = _format_entry_term(self.term, pinned=self.pinned)
        if self.aliases:
            return f"{head} {_ALIAS_SEPARATOR} {', '.join(self.aliases)}"
        return head


@dataclass(frozen=True)
class AmbiguousAlias:
    alias: str
    terms: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {"alias": self.alias, "terms": list(self.terms)}


@dataclass(frozen=True)
class HotwordsLineIssue:
    line_no: int
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {"line_no": self.line_no, "reason": self.reason}


@dataclass(frozen=True)
class HotwordsTable:
    entries: tuple[HotwordEntry, ...] = ()
    path: Path | None = None
    exists: bool = False
    encoding_error: str = ""
    conflict_lines: tuple[int, ...] = ()
    invalid_lines: tuple[HotwordsLineIssue, ...] = ()
    legacy_sections: tuple[str, ...] = ()
    ambiguous_aliases: tuple[AmbiguousAlias, ...] = ()
    alias_warnings: tuple[str, ...] = ()
    file_warnings: tuple[str, ...] = ()
    size_limit_exceeded: bool = False
    entry_limit_exceeded: bool = False
    total_valid_entries: int = 0

    @property
    def terms(self) -> tuple[str, ...]:
        return tuple(e.term for e in self.entries)

    @property
    def stage1_terms(self) -> tuple[str, ...]:
        return tuple(e.term for e in order_stage1_entries(self.entries))

    @property
    def stage2_entries(self) -> tuple[HotwordEntry, ...]:
        return tuple(order_stage2_entries(self.entries))

    @property
    def warnings_count(self) -> int:
        return (
            len(self.conflict_lines)
            + len(self.invalid_lines)
            + len(self.legacy_sections)
            + len(self.ambiguous_aliases)
            + len(self.alias_warnings)
            + len(self.file_warnings)
            + (1 if self.encoding_error else 0)
            + (1 if self.size_limit_exceeded else 0)
            + (1 if self.entry_limit_exceeded else 0)
        )

    def diagnostic_warnings(self) -> list[str]:
        out: list[str] = []
        if self.encoding_error:
            out.append(self.encoding_error)
        out.extend(self.file_warnings)
        if self.size_limit_exceeded:
            out.append(
                f"file exceeded {HOTWORDS_MAX_BYTES // 1024} KiB read limit; trailing content ignored"
            )
        if self.entry_limit_exceeded:
            out.append(
                f"entry count ({self.total_valid_entries}) exceeded {HOTWORDS_MAX_ENTRIES} limit; "
                "trailing entries ignored"
            )
        if self.conflict_lines:
            lines_s = ", ".join(str(ln) for ln in self.conflict_lines)
            out.append(f"unresolved git conflict block(s) skipped at line(s): {lines_s}")
        if self.legacy_sections:
            out.append(
                f"legacy section header(s) ignored (entries merged flat): {', '.join(self.legacy_sections)}"
            )
        for amb in self.ambiguous_aliases:
            out.append(
                f"ambiguous alias {amb.alias!r} hidden across multiple terms: {', '.join(amb.terms)}"
            )
        out.extend(self.alias_warnings)
        for issue in self.invalid_lines:
            out.append(f"invalid line {issue.line_no} skipped: {issue.reason}")
        return out

    def as_entries_list(self) -> list[dict[str, Any]]:
        return [
            {"term": e.term, "aliases": list(e.aliases), "pinned": e.pinned}
            for e in self.entries
        ]


@dataclass(frozen=True)
class SuppressEntry:
    term: str
    whole_term: bool = True
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class SuppressConflict:
    kind: str  # "whole_term" | "alias"
    term: str
    alias: str = ""
    suppress_term: str = ""
    suppress_alias: str = ""

    @property
    def message(self) -> str:
        if self.kind == "whole_term":
            return f"term {self.term!r} is suppressed as a whole term in suppress.txt"
        return f"alias {self.alias!r} for {self.term!r} is suppressed in suppress.txt"

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "term": self.term,
            "alias": self.alias,
            "suppress_term": self.suppress_term or self.term,
            "suppress_alias": self.suppress_alias or self.alias,
            "message": self.message,
        }


@dataclass(frozen=True)
class SuppressTable:
    entries: tuple[SuppressEntry, ...] = ()
    whole_terms: tuple[str, ...] = ()
    suppressed_aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    path: Path | None = None
    exists: bool = False
    encoding_error: str = ""
    conflict_lines: tuple[int, ...] = ()
    invalid_lines: tuple[HotwordsLineIssue, ...] = ()
    file_warnings: tuple[str, ...] = ()
    size_limit_exceeded: bool = False
    entry_limit_exceeded: bool = False
    total_rules: int = 0

    @property
    def whole_term_lows(self) -> frozenset[str]:
        return frozenset(normalize_hotword_key(t) for t in self.whole_terms)

    def is_whole_suppressed(self, term: str) -> bool:
        low = normalize_hotword_key(term)
        return bool(low and low in self.whole_term_lows)

    def suppressed_aliases_for(self, term: str) -> tuple[str, ...]:
        low = normalize_hotword_key(term)
        return self.suppressed_aliases.get(low, ()) if low else ()

    def is_alias_suppressed(self, term: str, alias: str) -> bool:
        al_low = normalize_hotword_key(alias)
        if not al_low:
            return False
        return any(normalize_hotword_key(a) == al_low for a in self.suppressed_aliases_for(term))

    @property
    def has_read_error(self) -> bool:
        return bool(self.encoding_error or self.file_warnings)

    @property
    def warnings_count(self) -> int:
        return (
            len(self.conflict_lines)
            + len(self.invalid_lines)
            + len(self.file_warnings)
            + (1 if self.encoding_error else 0)
            + (1 if self.size_limit_exceeded else 0)
            + (1 if self.entry_limit_exceeded else 0)
        )

    def diagnostic_warnings(self) -> list[str]:
        out: list[str] = []
        if self.encoding_error:
            out.append(self.encoding_error)
        out.extend(self.file_warnings)
        if self.size_limit_exceeded:
            out.append(
                f"suppress file exceeded {HOTWORDS_MAX_BYTES // 1024} KiB read limit; trailing content ignored"
            )
        if self.entry_limit_exceeded:
            out.append(
                f"suppress rule count ({self.total_rules}) exceeded {SUPPRESS_MAX_RULES} limit; "
                "trailing rules ignored"
            )
        if self.conflict_lines:
            lines_s = ", ".join(str(ln) for ln in self.conflict_lines)
            out.append(f"unresolved git conflict block(s) skipped at line(s): {lines_s}")
        for issue in self.invalid_lines:
            out.append(f"invalid line {issue.line_no} skipped: {issue.reason}")
        return out


def resolve_personal_hotwords_path(
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> Path | None:
    """Return ``<app_home>/hotwords/personal.txt`` (or ``None`` if hermetic env has no home)."""
    app_home = resolve_app_home_dir(env, home_dir=home_dir)
    if app_home is None:
        return None
    return app_home / "hotwords" / "personal.txt"


def resolve_suppress_hotwords_path(
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
    hotwords_path: str | Path | None = None,
) -> Path | None:
    """Return sibling ``suppress.txt`` next to ``hotwords_path`` (or ``<app_home>/hotwords/suppress.txt``)."""
    if hotwords_path is not None:
        if isinstance(hotwords_path, Path):
            base: Path | None = hotwords_path
        else:
            raw = hotwords_path.strip()
            base = expand_user_path(raw, env=env) if raw else None
        if base is not None:
            return base.parent / "suppress.txt"
    personal = resolve_personal_hotwords_path(env=env, home_dir=home_dir)
    if personal is None:
        return None
    return personal.parent / "suppress.txt"


def dedupe_hotwords_ci(words: Sequence[str]) -> list[str]:
    """Case-insensitive deduplication preserving first-seen original casing."""
    out: list[str] = []
    seen_low: set[str] = set()
    for raw in words:
        w = raw.strip()
        if w and (low := normalize_hotword_key(w)) not in seen_low:
            seen_low.add(low)
            out.append(w)
    return out


def _split_physical_lines(text: str, *, keepends: bool = False) -> list[str]:
    """Split ``text`` strictly on ``\\r\\n`` or ``\\n`` (never on Unicode line separators)."""
    if not text:
        return []
    out: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        nl = text.find("\n", start)
        if nl == -1:
            out.append(text[start:])
            break
        end = nl + 1
        if keepends:
            out.append(text[start:end])
        else:
            body_end = nl - 1 if nl > start and text[nl - 1] == "\r" else nl
            out.append(text[start:body_end])
        start = end
    return out


def _has_forbidden_line_chars(raw: str) -> bool:
    return bool(_CTRL_CHAR_RE.search(raw) or any(ch in _UNICODE_LINE_SEPS for ch in raw))


def validate_hotword_term(raw: str) -> str:
    """Validate and normalize a single canonical hotword term for ``personal.txt``."""
    if not isinstance(raw, str):
        raise ValueError(f"hotword must be a string, got {type(raw).__name__}")
    if _has_forbidden_line_chars(raw):
        raise ValueError(f"hotword contains newline or control characters: {raw!r}")
    term = raw.strip()
    if not term:
        raise ValueError("hotword must not be empty")
    if len(term) > MAX_HOTWORD_TERM_CHARS:
        raise ValueError(
            f"hotword {term!r} is too long ({len(term)} chars; maximum is {MAX_HOTWORD_TERM_CHARS})"
        )
    if _XML_BRACKET_RE.search(term):
        raise ValueError(f"hotword {term!r} cannot contain XML angle brackets '<' or '>'")
    if _CJK_SENTENCE_PUNCT_RE.search(term):
        raise ValueError(f"hotword {term!r} cannot contain CJK sentence punctuation ('。', '！', '？', '；')")
    if term.startswith("[") and term.endswith("]"):
        raise ValueError(f"hotword {term!r} conflicts with section header syntax '[section]'")
    if term.startswith("#"):
        raise ValueError(f"hotword {term!r} cannot start with '#' (comment line prefix)")
    if term.startswith(r"\!"):
        raise ValueError(
            f"hotword {term!r} cannot start with '\\!' (reserved file escape prefix for literal '!')"
        )
    if _INLINE_COMMENT_RE.search(term):
        raise ValueError(f"hotword {term!r} cannot contain whitespace followed by '#' (inline comment syntax)")
    if _ALIAS_SEPARATOR in term:
        raise ValueError(
            f"hotword {term!r} cannot contain alias separator '{_ALIAS_SEPARATOR}' (pass aliases separately)"
        )
    return term


def validate_hotword_alias(raw: str) -> str:
    """Validate and normalize a single mishearing alias (2..24 chars, safe morphology)."""
    if not isinstance(raw, str):
        raise ValueError(f"mishearing alias must be a string, got {type(raw).__name__}")
    if _has_forbidden_line_chars(raw):
        raise ValueError(f"mishearing alias contains newline or control characters: {raw!r}")
    alias = raw.strip()
    if not alias:
        raise ValueError("mishearing alias must not be empty")
    if _ALIAS_SEPARATOR in alias or _ALIAS_SPLIT_RE.search(alias):
        raise ValueError(f"mishearing alias {alias!r} cannot contain ',' / '，' or '{_ALIAS_SEPARATOR}'")
    if alias.startswith("#") or _INLINE_COMMENT_RE.search(alias):
        raise ValueError(f"mishearing alias {alias!r} conflicts with '#' comment syntax")
    if _XML_BRACKET_RE.search(alias):
        raise ValueError(f"mishearing alias {alias!r} cannot contain XML angle brackets '<' or '>'")
    if _CJK_SENTENCE_PUNCT_RE.search(alias):
        raise ValueError(
            f"mishearing alias {alias!r} cannot contain CJK sentence punctuation ('。', '！', '？', '；')"
        )
    if len(alias) < MIN_HOTWORD_ALIAS_CHARS:
        raise ValueError(
            f"mishearing alias {alias!r} is too short (single-character aliases are rejected to prevent false replacements)"
        )
    if len(alias) > MAX_HOTWORD_ALIAS_CHARS:
        raise ValueError(
            f"mishearing alias {alias!r} is too long ({len(alias)} chars; maximum is {MAX_HOTWORD_ALIAS_CHARS})"
        )
    return alias


def is_short_ascii_hotword_alias(alias: str) -> bool:
    """Return True for 2-character pure-ASCII aliases that carry high false-replacement risk."""
    return len(alias) == 2 and alias.isascii()


def validate_hotword_aliases(
    term: str,
    aliases: Sequence[str],
    *,
    existing_canonical_lows: set[str] | frozenset[str] = frozenset(),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Validate, split (by ',' or '，'), deduplicate, and check guardrails for mishearing aliases.

    Returns ``(clean_aliases, warnings)``. Raises ``ValueError`` on empty aliases, <2 or >24 char aliases,
    >5 aliases, self-conflicts, or conflicts with any canonical term in ``existing_canonical_lows``.
    Emits a non-blocking warning for 2-character pure-ASCII aliases.
    """
    term_clean = term.strip()
    term_low = normalize_hotword_key(term_clean)
    clean: list[str] = []
    seen_low: set[str] = set()
    warnings: list[str] = []

    for raw_item in aliases:
        if not isinstance(raw_item, str):
            raise ValueError(f"mishearing alias must be a string, got {type(raw_item).__name__}")
        if _has_forbidden_line_chars(raw_item):
            raise ValueError(f"mishearing alias contains newline or control characters: {raw_item!r}")
        for piece in _ALIAS_SPLIT_RE.split(raw_item):
            alias = validate_hotword_alias(piece)
            al_low = normalize_hotword_key(alias)
            if al_low == term_low:
                raise ValueError(f"mishearing alias {alias!r} cannot match its own canonical term {term_clean!r}")
            if al_low in existing_canonical_lows:
                raise ValueError(f"mishearing alias {alias!r} conflicts with an existing canonical hotword")
            if al_low in seen_low:
                continue
            seen_low.add(al_low)
            clean.append(alias)

    if len(clean) > MAX_HOTWORD_ALIASES:
        raise ValueError(
            f"too many mishearing aliases for {term_clean!r}: {len(clean)} exceeds maximum of {MAX_HOTWORD_ALIASES}"
        )

    for alias in clean:
        # Deliberate boundary: 2-character non-ASCII aliases (e.g. CJK "千问"/"黑盒"/"私信") are normal
        # phonetic mishearings; warn only on 2-character pure-ASCII aliases (e.g. "ai"/"go") with high collision risk.
        if is_short_ascii_hotword_alias(alias):
            warnings.append(
                f"2-character mishearing alias {alias!r} for {term_clean!r} may risk colliding with common words; "
                "keep only if you observe repeated ASR mishearings"
            )

    return tuple(clean), tuple(warnings)


def _strip_line_comment(raw_line: str) -> str:
    """Strip standalone leading '#' comments and whitespace-preceded inline ' #' comments.

    Preserves '#' inside tokens such as ``C#``, ``F#``, or ``Issue#42``.
    Only strips ASCII spaces at edges so control / Unicode line separators remain visible to validation.
    """
    stripped = raw_line.strip(" ")
    if not stripped or stripped.startswith("#"):
        return ""
    m = _INLINE_COMMENT_RE.search(stripped)
    if m is not None:
        return stripped[: m.start()].strip(" ")
    return stripped


def _parse_section_header(cleaned_line: str) -> str | None:
    """Return raw section header text ``[name]`` if ``cleaned_line`` matches ``[name]``, else ``None``."""
    m = _SECTION_HEADER_RE.match(cleaned_line)
    if m is None:
        return None
    inner = m.group(1).strip()
    return f"[{inner}]" if inner else None


def _parse_entry_cleaned_line(cleaned: str) -> tuple[str, tuple[str, ...], bool]:
    """Parse a comment-stripped non-header line into ``(canonical_term, valid_aliases, pinned)``.

    Supports ``Term``, ``!Term``, ``\\!Term``, ``!\\!Term``, and optional ``<- alias1, alias2``.
    Raises ``ValueError`` if canonical term or any non-empty alias violates morphology guardrails.
    """
    if _ALIAS_SEPARATOR in cleaned:
        left_raw, right_raw = cleaned.split(_ALIAS_SEPARATOR, 1)
    else:
        left_raw, right_raw = cleaned, None

    left = left_raw.strip(" ")
    pinned = False
    if left.startswith("!"):
        pinned = True
        left = left[1:].strip(" ")
    if left.startswith(r"\!"):
        left = left[1:]

    term = validate_hotword_term(left)
    term_low = normalize_hotword_key(term)

    aliases: list[str] = []
    if right_raw is not None:
        for piece in _ALIAS_SPLIT_RE.split(right_raw):
            if not piece.strip(" "):
                continue
            al = validate_hotword_alias(piece)
            if normalize_hotword_key(al) == term_low:
                continue
            aliases.append(al)

    return term, tuple(aliases), pinned


@dataclass
class _PassARecord:
    pinned_spellings: list[str] = field(default_factory=list)
    unpinned_spellings: list[str] = field(default_factory=list)
    raw_aliases_by_low: dict[str, list[str]] = field(default_factory=dict)


def _parse_hotwords_core(
    text: str,
    *,
    path: Path | None = None,
    exists: bool = True,
    size_limit_exceeded: bool = False,
) -> tuple[HotwordsTable, dict[str, tuple[str, ...]]]:
    """Two-pass flat parser returning ``(HotwordsTable, raw_alias_owners_by_low)``."""
    clean_text = text[1:] if text.startswith("\ufeff") else text

    collected_order: list[str] = []
    records: dict[str, _PassARecord] = {}
    overflow_canonical_keys: set[str] = set()
    conflict_lines: list[int] = []
    invalid_lines: list[HotwordsLineIssue] = []
    legacy_sections: list[str] = []
    legacy_seen: set[str] = set()
    conflict_depth = 0

    for line_no, line_body in enumerate(_split_physical_lines(clean_text, keepends=False), start=1):
        # 1. Git conflict block state machine (handles 2-way, diff3 |||||||, nested, and unclosed EOF)
        cm = _CONFLICT_MARKER_RE.match(line_body)
        if cm is not None:
            marker = cm.group(1)
            if marker == "<<<<<<<":
                if conflict_depth == 0:
                    conflict_lines.append(line_no)
                conflict_depth += 1
                continue
            if conflict_depth > 0:
                if marker == ">>>>>>>":
                    conflict_depth -= 1
                continue
        elif conflict_depth > 0:
            continue

        # 2. Reject Unicode line separators anywhere on a physical line before stripping
        if any(ch in _UNICODE_LINE_SEPS for ch in line_body):
            invalid_lines.append(
                HotwordsLineIssue(line_no=line_no, reason="contains Unicode line separator")
            )
            continue

        cleaned = _strip_line_comment(line_body)
        if not cleaned:
            continue

        # 3. Legacy [section] header: skip with warning, merge following entries flat
        sec = _parse_section_header(cleaned)
        if sec is not None:
            sec_low = normalize_hotword_key(sec)
            if sec_low not in legacy_seen:
                legacy_seen.add(sec_low)
                legacy_sections.append(sec)
            continue

        # 4. Morphology-validated entry parsing
        try:
            term, line_aliases, line_pinned = _parse_entry_cleaned_line(cleaned)
        except ValueError as exc:
            invalid_lines.append(HotwordsLineIssue(line_no=line_no, reason=str(exc)))
            continue

        low = normalize_hotword_key(term)
        rec = records.get(low)
        if rec is None:
            if len(collected_order) >= HOTWORDS_MAX_ENTRIES:
                overflow_canonical_keys.add(low)
                continue
            collected_order.append(low)
            rec = _PassARecord()
            records[low] = rec

        if line_pinned:
            rec.pinned_spellings.append(term)
        else:
            rec.unpinned_spellings.append(term)
        for al in line_aliases:
            rec.raw_aliases_by_low.setdefault(normalize_hotword_key(al), []).append(al)

    # Pass A global indices (NO premature 5-alias truncation, NO premature collision filtering)
    all_canonical_keys: set[str] = set(collected_order)
    winning_terms: dict[str, str] = {}
    winning_pinned: dict[str, bool] = {}
    alias_to_canonicals: dict[str, set[str]] = {}
    alias_spellings_global: dict[str, set[str]] = {}

    for low in collected_order:
        rec = records[low]
        is_pinned = bool(rec.pinned_spellings)
        winning_pinned[low] = is_pinned
        winning_terms[low] = min(rec.pinned_spellings if is_pinned else rec.unpinned_spellings)
        for al_low, spellings in rec.raw_aliases_by_low.items():
            alias_to_canonicals.setdefault(al_low, set()).add(low)
            alias_spellings_global.setdefault(al_low, set()).update(spellings)

    # Full raw alias ownership map for edit-side bidirectional checks (includes ambiguous & >5 aliases)
    raw_alias_owners: dict[str, tuple[str, ...]] = {
        al_low: tuple(
            sorted(
                (winning_terms[owner_low] for owner_low in owner_lows),
                key=lambda t: (normalize_hotword_key(t), t),
            )
        )
        for al_low, owner_lows in alias_to_canonicals.items()
    }

    # Pass B adjudication: canonical collisions, ambiguous aliases (>=2 owners), then sort & cap at 5
    ambiguous_keys: set[str] = set()
    ambiguous_list: list[AmbiguousAlias] = []
    for al_low, owner_lows in alias_to_canonicals.items():
        if al_low in all_canonical_keys:
            continue
        if len(owner_lows) >= 2:
            ambiguous_keys.add(al_low)
            rep_alias = min(alias_spellings_global[al_low])
            ambiguous_list.append(AmbiguousAlias(alias=rep_alias, terms=raw_alias_owners[al_low]))
    ambiguous_list.sort(key=lambda a: (normalize_hotword_key(a.alias), a.alias))

    entries: list[HotwordEntry] = []
    alias_warnings: list[str] = []
    for low in collected_order:
        term = winning_terms[low]
        rec = records[low]
        eff_aliases: list[str] = []
        for al_low in sorted(rec.raw_aliases_by_low):
            rep_al = min(rec.raw_aliases_by_low[al_low])
            if al_low in all_canonical_keys:
                alias_warnings.append(
                    f"alias {rep_al!r} for {term!r} ignored (conflicts with canonical term {winning_terms[al_low]!r})"
                )
                continue
            if al_low in ambiguous_keys:
                continue
            eff_aliases.append(rep_al)
        eff_aliases.sort(key=lambda a: (normalize_hotword_key(a), a))
        entries.append(
            HotwordEntry(
                term=term,
                aliases=tuple(eff_aliases[:MAX_HOTWORD_ALIASES]),
                pinned=winning_pinned[low],
            )
        )

    total_valid_entries = len(collected_order) + len(overflow_canonical_keys)
    table = HotwordsTable(
        entries=tuple(entries),
        path=path,
        exists=exists,
        conflict_lines=tuple(conflict_lines),
        invalid_lines=tuple(invalid_lines),
        legacy_sections=tuple(legacy_sections),
        ambiguous_aliases=tuple(ambiguous_list),
        alias_warnings=tuple(alias_warnings),
        size_limit_exceeded=size_limit_exceeded,
        entry_limit_exceeded=bool(overflow_canonical_keys),
        total_valid_entries=total_valid_entries,
    )
    return table, raw_alias_owners


def parse_hotwords_text(
    text: str,
    *,
    path: Path | None = None,
    exists: bool = True,
    size_limit_exceeded: bool = False,
) -> HotwordsTable:
    """Parse flat ``personal.txt`` with ``!`` pinning, ``<-`` aliases, conflict skipping, and two-pass adjudication."""
    table, _ = _parse_hotwords_core(
        text,
        path=path,
        exists=exists,
        size_limit_exceeded=size_limit_exceeded,
    )
    return table


def order_stage1_entries(entries: Sequence[HotwordEntry]) -> list[HotwordEntry]:
    """Order entries for Stage 1 ASR: pinned -> effective-aliased -> plain, preserving file order within each tier."""
    return sorted(
        entries,
        key=lambda e: 0 if e.pinned else (1 if e.aliases else 2),
    )


def order_stage2_entries(entries: Sequence[HotwordEntry]) -> list[HotwordEntry]:
    """Order entries for Stage 2 Block 0: pinned -> effective-aliased -> plain, preserving file order within each tier."""
    return order_stage1_entries(entries)


def clear_hotwords_cache() -> None:
    """Clear in-process stat-validated hotwords file cache and encoding-warning state."""
    with _HOTWORDS_CACHE_LOCK:
        _HOTWORDS_CACHE.clear()
        _HOTWORDS_BAD_ENCODING_WARNED.clear()


class _BadHotwordsEncodingError(ValueError):
    """Internal marker for non-UTF-8 or NUL-containing hotwords files."""


def _describe_encoding_error(
    target: Path,
    raw_bytes: bytes,
    exc: UnicodeDecodeError | None = None,
) -> str:
    if raw_bytes.startswith(b"\xff\xfe\x00\x00"):
        enc_hint = "UTF-32 LE BOM detected"
    elif raw_bytes.startswith(b"\x00\x00\xfe\xff"):
        enc_hint = "UTF-32 BE BOM detected"
    elif raw_bytes.startswith(b"\xff\xfe"):
        enc_hint = "UTF-16 LE BOM detected"
    elif raw_bytes.startswith(b"\xfe\xff"):
        enc_hint = "UTF-16 BE BOM detected"
    elif b"\x00" in raw_bytes:
        enc_hint = "NUL byte detected (likely UTF-16/UTF-32 without BOM or binary file)"
    elif exc is not None:
        enc_hint = f"invalid UTF-8 byte at offset {exc.start}"
    else:  # pragma: no cover - defensive fallback
        enc_hint = "invalid UTF-8"
    return f"hotwords file {target} is not valid UTF-8 ({enc_hint}); please re-save it as UTF-8"


def _decode_hotwords_bytes(target: Path, raw_bytes: bytes) -> tuple[str, bool]:
    """Decode UTF-8 (with optional UTF-8 BOM), rejecting NUL bytes and non-UTF-8 encodings."""
    if b"\x00" in raw_bytes:
        raise _BadHotwordsEncodingError(_describe_encoding_error(target, raw_bytes))
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    try:
        text = raw_bytes[3:].decode("utf-8") if has_bom else raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _BadHotwordsEncodingError(_describe_encoding_error(target, raw_bytes, exc)) from None
    return text, has_bom


def _warn_bad_encoding_once(
    cache_key: str,
    sig: tuple[int, int, int, int, int],
    message: str,
) -> None:
    emit = False
    with _HOTWORDS_CACHE_LOCK:
        if _HOTWORDS_BAD_ENCODING_WARNED.get(cache_key) != sig:
            if (
                len(_HOTWORDS_BAD_ENCODING_WARNED) >= _HOTWORDS_CACHE_MAX
                and cache_key not in _HOTWORDS_BAD_ENCODING_WARNED
            ):
                _HOTWORDS_BAD_ENCODING_WARNED.pop(next(iter(_HOTWORDS_BAD_ENCODING_WARNED)), None)
            _HOTWORDS_BAD_ENCODING_WARNED[cache_key] = sig
            emit = True
    if emit:
        try:
            print(
                f"[agent-voice-input] WARN: {message}; skipping manual hotwords until fixed",
                file=sys.stderr,
                flush=True,
            )
        except Exception:  # pragma: no cover - stderr write failure during diagnostic warning
            pass


def _ensure_hotwords_parent_dirs(
    target: Path,
    *,
    env: Mapping[str, str] | None = None,
    create: bool,
) -> None:
    """Validate/create logical ``app_home`` (when applicable) and ``target.parent`` via ``ensure_app_dir``."""
    app_home: Path | None = None
    try:
        app_home = resolve_app_home_dir(env)
    except ConfigError:
        app_home = None

    parent = target.parent
    if app_home is not None and (parent == app_home / "hotwords" or parent == app_home):
        ensure_app_dir(app_home, create=create)
    elif parent.name == "hotwords" and parent.parent.name == ".agent-voice-input":
        ensure_app_dir(parent.parent, create=create)
    ensure_app_dir(parent, create=create)


def _read_bounded_fd(fd: int, limit_bytes: int) -> bytes:
    """Read up to ``limit_bytes`` from an open file descriptor."""
    chunks: list[bytes] = []
    remaining = limit_bytes
    while remaining > 0:
        chunk = os.read(fd, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _evict_cache_key(cache_key: str, *, use_cache: bool) -> None:
    with _HOTWORDS_CACHE_LOCK:
        if use_cache:
            _HOTWORDS_CACHE.pop(cache_key, None)
        _HOTWORDS_BAD_ENCODING_WARNED.pop(cache_key, None)


def _invalidate_hotwords_cache_entry(cache_key: str) -> None:
    """Drop a single cached hotwords table entry without clearing bad-encoding warning state."""
    with _HOTWORDS_CACHE_LOCK:
        _HOTWORDS_CACHE.pop(cache_key, None)


def _store_cache_entry(cache_key: str, sig: tuple[int, int, int, int, int], table: HotwordsTable) -> None:
    with _HOTWORDS_CACHE_LOCK:
        if len(_HOTWORDS_CACHE) >= _HOTWORDS_CACHE_MAX and cache_key not in _HOTWORDS_CACHE:
            _HOTWORDS_CACHE.pop(next(iter(_HOTWORDS_CACHE)), None)
        _HOTWORDS_CACHE[cache_key] = (sig, table)


def _realpath_or_abspath(path_spec: str) -> str:
    try:
        return os.path.realpath(path_spec)
    except OSError:
        return os.path.abspath(path_spec)


def _hotwords_cache_key(target: Path) -> str:
    """Resolve canonical parent directory without dereferencing a leaf symlink/reparse target."""
    raw = str(target)
    drive, tail = os.path.splitdrive(raw)
    stripped_tail = tail.rstrip(os.sep + (os.altsep or ""))
    if stripped_tail:
        raw = drive + stripped_tail
    raw_parent, leaf = os.path.split(raw)
    if leaf and leaf not in (".", ".."):
        real_parent = _realpath_or_abspath(raw_parent or ".")
        return os.path.normcase(os.path.join(real_parent, leaf))
    return os.path.normcase(_realpath_or_abspath(raw))


def _is_leaf_link_without_nofollow(target: Path) -> bool:
    """Best-effort pre-open symlink/reparse check on platforms lacking ``os.O_NOFOLLOW``."""
    try:
        st_pre = os.lstat(target)
    except OSError:
        return False
    return stat.S_ISLNK(st_pre.st_mode) or _os_compat.is_reparse_link(st_pre)


def _load_hotwords_core(
    path_str: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
    strict_encoding: bool = False,
) -> tuple[HotwordsTable, str | None]:
    """Load and parse ``personal.txt`` with ``O_NOFOLLOW``, 256 KiB bounded read, and realpath stat caching."""
    if path_str is None:
        target = resolve_personal_hotwords_path(env=env)
    elif isinstance(path_str, Path):
        target = path_str
    else:
        raw_spec = path_str.strip()
        target = expand_user_path(raw_spec, env=env) if raw_spec else None

    if target is None:
        return HotwordsTable(path=None, exists=False), None

    cache_key = _hotwords_cache_key(target)
    try:
        _ensure_hotwords_parent_dirs(target, env=env, create=False)
    except ConfigError as exc:
        _evict_cache_key(cache_key, use_cache=use_cache)
        return HotwordsTable(path=target, exists=False, file_warnings=(str(exc),)), None

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    binary = getattr(os, "O_BINARY", 0)
    if nofollow == 0 and _is_leaf_link_without_nofollow(target):
        _evict_cache_key(cache_key, use_cache=use_cache)
        warn = (
            f"refusing to read hotwords through symlink {target}; "
            "symlink the hotwords/ directory instead"
        )
        return HotwordsTable(path=target, exists=False, file_warnings=(warn,)), None
    try:
        fd = os.open(str(target), os.O_RDONLY | nofollow | binary)
    except FileNotFoundError:
        _evict_cache_key(cache_key, use_cache=use_cache)
        return HotwordsTable(path=target, exists=False), None
    except OSError as exc:
        st_err: os.stat_result | None = None
        try:
            st_err = os.lstat(target)
        except OSError:
            pass
        _evict_cache_key(cache_key, use_cache=use_cache)
        if st_err is not None:
            if stat.S_ISLNK(st_err.st_mode):
                warn = (
                    f"refusing to read hotwords through symlink {target}; "
                    "symlink the hotwords/ directory instead"
                )
                return HotwordsTable(path=target, exists=False, file_warnings=(warn,)), None
            if not stat.S_ISREG(st_err.st_mode):
                return HotwordsTable(path=target, exists=False), None
        return (
            HotwordsTable(
                path=target,
                exists=False,
                file_warnings=(f"cannot open hotwords file {target}: {exc}",),
            ),
            None,
        )

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            _evict_cache_key(cache_key, use_cache=use_cache)
            return HotwordsTable(path=target, exists=False), None

        sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino, st.st_dev)
        if use_cache:
            with _HOTWORDS_CACHE_LOCK:
                cached = _HOTWORDS_CACHE.get(cache_key)
                if cached is not None and cached[0] == sig:
                    if strict_encoding and cached[1].encoding_error:
                        raise ConfigError(cached[1].encoding_error)
                    return cached[1], None

        try:
            raw_bytes = _read_bounded_fd(fd, HOTWORDS_MAX_BYTES + 1)
        except OSError as exc:
            return (
                HotwordsTable(
                    path=target,
                    exists=False,
                    file_warnings=(f"cannot read hotwords file {target}: {exc}",),
                ),
                None,
            )
    finally:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - defensive close cleanup
            pass

    decode_bytes, size_limit_exceeded = _truncate_hotwords_bytes(raw_bytes)

    try:
        raw, _ = _decode_hotwords_bytes(target, decode_bytes)
    except _BadHotwordsEncodingError as exc:
        err_msg = str(exc)
        if strict_encoding:
            raise ConfigError(err_msg) from None
        _warn_bad_encoding_once(cache_key, sig, err_msg)
        bad_table = HotwordsTable(
            path=target,
            exists=True,
            encoding_error=err_msg,
            size_limit_exceeded=size_limit_exceeded,
        )
        if use_cache:
            _store_cache_entry(cache_key, sig, bad_table)
        return bad_table, None

    table = parse_hotwords_text(
        raw,
        path=target,
        exists=True,
        size_limit_exceeded=size_limit_exceeded,
    )
    with _HOTWORDS_CACHE_LOCK:
        _HOTWORDS_BAD_ENCODING_WARNED.pop(cache_key, None)
    if use_cache:
        _store_cache_entry(cache_key, sig, table)
    return table, raw


def _truncate_hotwords_bytes(raw_bytes: bytes) -> tuple[bytes, bool]:
    """Check ``HOTWORDS_MAX_BYTES`` cap and trim to the last complete line when exceeded."""
    if len(raw_bytes) <= HOTWORDS_MAX_BYTES:
        return raw_bytes, False
    prefix = raw_bytes[:HOTWORDS_MAX_BYTES]
    if b"\x00" in prefix:
        return prefix, True
    last_nl = prefix.rfind(b"\n")
    return (prefix[: last_nl + 1] if last_nl >= 0 else b""), True


def parse_suppress_text(
    text: str,
    *,
    path: Path | None = None,
    exists: bool = True,
    size_limit_exceeded: bool = False,
) -> SuppressTable:
    """Parse ``suppress.txt`` with independent rules (never called by runtime Stage 1/2).

    Supports ``Term`` (whole-term rejection) and ``Term <- wrong1, wrong2`` (targeted alias rejection).
    Unlike ``personal.txt``, allows >5 aliases, 2-character aliases without warnings, and cross-term
    shared mishearings; rejects ``!`` pin prefix (keeping ``\\!`` escape) and never downgrades
    malformed ``Term <-`` lines into whole-term suppression.
    """
    clean_text = text[1:] if text.startswith("\ufeff") else text

    term_display: dict[str, str] = {}
    whole_terms_map: dict[str, str] = {}
    aliases_by_low: dict[str, list[str]] = {}
    alias_seen_by_low: dict[str, set[str]] = {}
    overflow_whole_keys: set[str] = set()
    overflow_alias_keys: set[tuple[str, str]] = set()
    conflict_lines: list[int] = []
    invalid_lines: list[HotwordsLineIssue] = []
    conflict_depth = 0
    rule_count = 0

    for line_no, line_body in enumerate(_split_physical_lines(clean_text, keepends=False), start=1):
        cm = _CONFLICT_MARKER_RE.match(line_body)
        if cm is not None:
            marker = cm.group(1)
            if marker == "<<<<<<<":
                if conflict_depth == 0:
                    conflict_lines.append(line_no)
                conflict_depth += 1
                continue
            if conflict_depth > 0:
                if marker == ">>>>>>>":
                    conflict_depth -= 1
                continue
        elif conflict_depth > 0:
            continue

        if any(ch in _UNICODE_LINE_SEPS for ch in line_body):
            invalid_lines.append(
                HotwordsLineIssue(line_no=line_no, reason="contains Unicode line separator")
            )
            continue

        cleaned = _strip_line_comment(line_body)
        if not cleaned:
            continue

        has_arrow = _ALIAS_SEPARATOR in cleaned
        if has_arrow:
            left_raw, right_raw = cleaned.split(_ALIAS_SEPARATOR, 1)
        else:
            left_raw, right_raw = cleaned, None

        if _has_forbidden_line_chars(left_raw):
            invalid_lines.append(
                HotwordsLineIssue(
                    line_no=line_no,
                    reason=f"hotword contains newline or control characters: {left_raw!r}",
                )
            )
            continue
        left = left_raw.strip()
        if left.startswith("!"):
            invalid_lines.append(
                HotwordsLineIssue(
                    line_no=line_no,
                    reason="pin prefix '!' is not allowed in suppress.txt (escape literal '!' as '\\!')",
                )
            )
            continue
        if left.startswith(r"\!"):
            left = left[1:]

        try:
            term = validate_hotword_term(left)
        except ValueError as exc:
            invalid_lines.append(HotwordsLineIssue(line_no=line_no, reason=str(exc)))
            continue

        low = normalize_hotword_key(term)
        if not has_arrow:
            if low in whole_terms_map:
                continue
            if rule_count >= SUPPRESS_MAX_RULES:
                overflow_whole_keys.add(low)
                continue
            whole_terms_map[low] = term
            rule_count += 1
            term_display.setdefault(low, term)
            continue

        # Explicit '<-' line: NEVER degrade to whole-term suppression on empty/invalid right-hand side.
        pieces = [p for p in _ALIAS_SPLIT_RE.split(right_raw or "") if p.strip(" ")]
        if not pieces:
            invalid_lines.append(
                HotwordsLineIssue(line_no=line_no, reason="missing mishearing alias after '<-'")
            )
            continue

        parsed_aliases: list[str] = []
        line_err = ""
        for piece in pieces:
            try:
                parsed_aliases.append(validate_hotword_alias(piece))
            except ValueError as exc:
                line_err = str(exc)
                break
        if line_err:
            invalid_lines.append(HotwordsLineIssue(line_no=line_no, reason=line_err))
            continue

        valid_aliases = [al for al in parsed_aliases if normalize_hotword_key(al) != low]
        if not valid_aliases:
            invalid_lines.append(
                HotwordsLineIssue(
                    line_no=line_no,
                    reason=f"mishearing alias cannot match its own canonical term {term!r}",
                )
            )
            continue

        seen_als = alias_seen_by_low.setdefault(low, set())
        for al in valid_aliases:
            al_low = normalize_hotword_key(al)
            if al_low in seen_als:
                continue
            if rule_count >= SUPPRESS_MAX_RULES:
                overflow_alias_keys.add((low, al_low))
                continue
            seen_als.add(al_low)
            aliases_by_low.setdefault(low, []).append(al)
            rule_count += 1
            term_display.setdefault(low, term)

    entries = tuple(
        SuppressEntry(
            term=disp_term,
            whole_term=(low in whole_terms_map),
            aliases=tuple(aliases_by_low.get(low, ())),
        )
        for low, disp_term in term_display.items()
    )
    whole_terms = tuple(whole_terms_map[low] for low in term_display if low in whole_terms_map)
    suppressed_aliases = {low: tuple(als) for low, als in aliases_by_low.items() if als}
    total_rules = rule_count + len(overflow_whole_keys) + len(overflow_alias_keys)
    return SuppressTable(
        entries=entries,
        whole_terms=whole_terms,
        suppressed_aliases=suppressed_aliases,
        path=path,
        exists=exists,
        conflict_lines=tuple(conflict_lines),
        invalid_lines=tuple(invalid_lines),
        size_limit_exceeded=size_limit_exceeded,
        entry_limit_exceeded=bool(overflow_whole_keys or overflow_alias_keys),
        total_rules=total_rules,
    )


def load_suppress_table(
    path_str: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    hotwords_path: str | Path | None = None,
) -> SuppressTable:
    """Read-only uncached loader for ``suppress.txt`` with ``O_NOFOLLOW`` and 256 KiB cap.

    Never invoked by runtime Stage 1/2 hotwords projection.
    """
    if path_str is None:
        target = resolve_suppress_hotwords_path(env=env, hotwords_path=hotwords_path)
    elif isinstance(path_str, Path):
        target = path_str
    else:
        raw_spec = path_str.strip()
        target = expand_user_path(raw_spec, env=env) if raw_spec else None

    if target is None:
        return SuppressTable(path=None, exists=False)

    try:
        _ensure_hotwords_parent_dirs(target, env=env, create=False)
    except ConfigError as exc:
        return SuppressTable(path=target, exists=False, file_warnings=(str(exc),))

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    binary = getattr(os, "O_BINARY", 0)
    if nofollow == 0 and _is_leaf_link_without_nofollow(target):
        warn = (
            f"refusing to read suppress file through symlink {target}; "
            "symlink the hotwords/ directory instead"
        )
        return SuppressTable(path=target, exists=False, file_warnings=(warn,))
    try:
        fd = os.open(str(target), os.O_RDONLY | nofollow | nonblock | binary)
    except FileNotFoundError:
        return SuppressTable(path=target, exists=False)
    except OSError as exc:
        st_err_sup: os.stat_result | None = None
        try:
            st_err_sup = os.lstat(target)
        except OSError:
            pass
        if st_err_sup is not None:
            if stat.S_ISLNK(st_err_sup.st_mode):
                warn = (
                    f"refusing to read suppress file through symlink {target}; "
                    "symlink the hotwords/ directory instead"
                )
                return SuppressTable(path=target, exists=False, file_warnings=(warn,))
            if not stat.S_ISREG(st_err_sup.st_mode):
                return SuppressTable(
                    path=target,
                    exists=False,
                    file_warnings=(f"unsafe suppress target (not a regular file): {target}",),
                )
        return SuppressTable(
            path=target,
            exists=False,
            file_warnings=(f"cannot open suppress file {target}: {exc}",),
        )

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return SuppressTable(
                path=target,
                exists=False,
                file_warnings=(f"unsafe suppress target (not a regular file): {target}",),
            )
        try:
            raw_bytes = _read_bounded_fd(fd, HOTWORDS_MAX_BYTES + 1)
        except OSError as exc:
            return SuppressTable(
                path=target,
                exists=False,
                file_warnings=(f"cannot read suppress file {target}: {exc}",),
            )
    finally:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - defensive close cleanup
            pass

    decode_bytes, size_limit_exceeded = _truncate_hotwords_bytes(raw_bytes)
    try:
        raw, _ = _decode_hotwords_bytes(target, decode_bytes)
    except _BadHotwordsEncodingError as exc:
        return SuppressTable(
            path=target,
            exists=True,
            encoding_error=str(exc),
            size_limit_exceeded=size_limit_exceeded,
        )

    return parse_suppress_text(
        raw,
        path=target,
        exists=True,
        size_limit_exceeded=size_limit_exceeded,
    )


def find_suppress_conflicts(
    table: HotwordsTable,
    suppress: SuppressTable,
    *,
    raw_aliases_by_term: Mapping[str, Sequence[str]] | None = None,
) -> tuple[SuppressConflict, ...]:
    """Return whole-term and targeted-alias conflicts between ``personal.txt`` and ``suppress.txt``."""
    whole_by_low = {normalize_hotword_key(t): t for t in suppress.whole_terms}
    sup_term_by_low = {normalize_hotword_key(e.term): e.term for e in suppress.entries}
    conflicts: list[SuppressConflict] = []
    for entry in table.entries:
        low = normalize_hotword_key(entry.term)
        if low in whole_by_low:
            conflicts.append(
                SuppressConflict(
                    kind="whole_term",
                    term=entry.term,
                    suppress_term=whole_by_low[low],
                )
            )
            continue
        sup_als = suppress.suppressed_aliases.get(low)
        if not sup_als:
            continue
        sup_al_by_low = {normalize_hotword_key(a): a for a in sup_als}
        sup_term = sup_term_by_low.get(low, entry.term)
        seen_al_lows: set[str] = set()
        candidate_aliases: list[str] = list(entry.aliases)
        if raw_aliases_by_term is not None:
            candidate_aliases.extend(raw_aliases_by_term.get(low, ()))
        for al in candidate_aliases:
            al_low = normalize_hotword_key(al)
            if al_low in seen_al_lows:
                continue
            seen_al_lows.add(al_low)
            if al_low in sup_al_by_low:
                conflicts.append(
                    SuppressConflict(
                        kind="alias",
                        term=entry.term,
                        alias=al,
                        suppress_term=sup_term,
                        suppress_alias=sup_al_by_low[al_low],
                    )
                )
    return tuple(conflicts)


def load_hotwords_table(
    path_str: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
    strict_encoding: bool = False,
) -> HotwordsTable:
    """Load and parse ``personal.txt`` with ``O_NOFOLLOW``, 256 KiB bounded read, and realpath stat caching."""
    table, _ = _load_hotwords_core(
        path_str,
        env=env,
        use_cache=use_cache,
        strict_encoding=strict_encoding,
    )
    return table


@dataclass(frozen=True)
class HotwordsCheckResult:
    table: HotwordsTable
    parser_warnings: tuple[str, ...] = ()
    write_errors: tuple[str, ...] = ()
    write_warnings: tuple[str, ...] = ()
    term_lines: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    alias_lines: Mapping[str, tuple[tuple[str, int], ...]] = field(default_factory=dict)
    raw_aliases_by_term: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    canonical_display: Mapping[str, str] = field(default_factory=dict)
    term_errors: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    suppress_path: Path | None = None
    suppress_exists: bool = False
    suppress_table: SuppressTable | None = None
    suppress_warnings: tuple[str, ...] = ()
    suppress_conflicts: tuple[SuppressConflict, ...] = ()

    @property
    def ok(self) -> bool:
        return (
            self.table.warnings_count == 0
            and not self.write_errors
            and not self.write_warnings
        )

    @property
    def has_read_error(self) -> bool:
        return bool(self.table.encoding_error or self.table.file_warnings)


def _scan_hotwords_raw_text(
    raw_text: str,
    *,
    table: HotwordsTable | None = None,
) -> tuple[
    tuple[str, ...],
    tuple[str, ...],
    dict[str, tuple[int, ...]],
    dict[str, tuple[tuple[str, int], ...]],
    dict[str, tuple[str, ...]],
    dict[str, str],
    dict[str, tuple[str, ...]],
]:
    """Validate raw untruncated hotwords lines and collect physical line occurrences & per-term errors."""
    clean_text = raw_text[1:] if raw_text.startswith("\ufeff") else raw_text
    write_errors: list[str] = []
    write_warnings: list[str] = []

    canonical_display: dict[str, str] = {}
    term_lines_mut: dict[str, list[int]] = {}
    alias_lines_mut: dict[str, list[tuple[str, int]]] = {}
    raw_aliases_by_term: dict[str, list[str]] = {}
    raw_alias_lows_by_term: dict[str, set[str]] = {}
    alias_owners: dict[str, set[str]] = {}
    term_errors_mut: dict[str, list[str]] = {}

    conflict_depth = 0
    for line_no, line_body in enumerate(_split_physical_lines(clean_text, keepends=False), start=1):
        cm = _CONFLICT_MARKER_RE.match(line_body)
        if cm is not None:
            marker = cm.group(1)
            if marker == "<<<<<<<":
                conflict_depth += 1
                continue
            if conflict_depth > 0:
                if marker == ">>>>>>>":
                    conflict_depth -= 1
                continue
        elif conflict_depth > 0:
            continue

        if any(ch in _UNICODE_LINE_SEPS for ch in line_body):
            continue
        cleaned = _strip_line_comment(line_body)
        if not cleaned or _parse_section_header(cleaned) is not None:
            continue

        if _ALIAS_SEPARATOR in cleaned:
            left_raw, right_raw = cleaned.split(_ALIAS_SEPARATOR, 1)
        else:
            left_raw, right_raw = cleaned, None

        left = left_raw.strip(" ")
        if left.startswith("!"):
            left = left[1:].strip(" ")
        if left.startswith(r"\!"):
            left = left[1:]

        try:
            term = validate_hotword_term(left)
        except ValueError:
            continue

        term_low = normalize_hotword_key(term)
        canonical_display.setdefault(term_low, term)
        term_lines_mut.setdefault(term_low, []).append(line_no)
        raw_aliases_by_term.setdefault(term_low, [])
        raw_alias_lows_by_term.setdefault(term_low, set())

        if right_raw is not None:
            for piece in _ALIAS_SPLIT_RE.split(right_raw):
                try:
                    al = validate_hotword_alias(piece)
                except ValueError as exc:
                    msg = f"line {line_no} ({term!r}): {exc}"
                    write_errors.append(msg)
                    term_errors_mut.setdefault(term_low, []).append(msg)
                    continue
                al_low = normalize_hotword_key(al)
                if al_low == term_low:
                    msg = (
                        f"line {line_no} ({term!r}): mishearing alias {al!r} "
                        f"cannot match its own canonical term {term!r}"
                    )
                    write_errors.append(msg)
                    term_errors_mut.setdefault(term_low, []).append(msg)
                    continue
                alias_lines_mut.setdefault(al_low, []).append((canonical_display[term_low], line_no))
                if al_low not in raw_alias_lows_by_term[term_low]:
                    raw_alias_lows_by_term[term_low].add(al_low)
                    raw_aliases_by_term[term_low].append(al)
                alias_owners.setdefault(al_low, set()).add(canonical_display[term_low])

    all_canonical_lows = set(canonical_display)
    if table is not None:
        all_canonical_lows |= {normalize_hotword_key(e.term) for e in table.entries}

    for term_low, aliases in raw_aliases_by_term.items():
        if not aliases:
            continue
        term = canonical_display[term_low]
        other_canonicals = all_canonical_lows - {term_low}
        try:
            _, warns = validate_hotword_aliases(
                term,
                aliases,
                existing_canonical_lows=other_canonicals,
            )
            write_warnings.extend(warns)
        except ValueError as exc:
            msg = f"{term!r}: {exc}"
            write_errors.append(msg)
            term_errors_mut.setdefault(term_low, []).append(msg)
            for al in aliases:
                if normalize_hotword_key(al) in other_canonicals and "conflicts with an existing canonical" not in str(exc):
                    c_msg = f"{term!r}: mishearing alias {al!r} conflicts with an existing canonical hotword"
                    write_errors.append(c_msg)
                    term_errors_mut.setdefault(term_low, []).append(c_msg)
                # Same boundary as validate_hotword_aliases: warn only on 2-character pure-ASCII aliases.
                if len(al) == 2 and al.isascii():
                    write_warnings.append(
                        f"2-character mishearing alias {al!r} for {term!r} may risk colliding with common words; "
                        "keep only if you observe repeated ASR mishearings"
                    )

    for al_low, owners in sorted(alias_owners.items()):
        if len(owners) >= 2:
            write_errors.append(
                f"alias {al_low!r} claimed by multiple entries: {', '.join(sorted(owners))}"
            )

    return (
        tuple(write_errors),
        tuple(write_warnings),
        {k: tuple(v) for k, v in term_lines_mut.items()},
        {k: tuple(v) for k, v in alias_lines_mut.items()},
        {k: tuple(v) for k, v in raw_aliases_by_term.items()},
        canonical_display,
        {k: tuple(v) for k, v in term_errors_mut.items()},
    )


def validate_hotwords_raw_text(
    raw_text: str,
    *,
    table: HotwordsTable | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Validate raw untruncated ``personal.txt`` lines with write-side rules before read-side drops/truncation."""
    eff_table = table if table is not None else parse_hotwords_text(raw_text)
    write_errors, write_warnings, _, _, _, _, _ = _scan_hotwords_raw_text(raw_text, table=eff_table)
    return write_errors, write_warnings


def _build_check_result(
    table: HotwordsTable,
    *,
    env: Mapping[str, str] | None = None,
    write_errors: tuple[str, ...] = (),
    write_warnings: tuple[str, ...] = (),
    term_lines: Mapping[str, tuple[int, ...]] | None = None,
    alias_lines: Mapping[str, tuple[tuple[str, int], ...]] | None = None,
    raw_aliases_by_term: Mapping[str, tuple[str, ...]] | None = None,
    canonical_display: Mapping[str, str] | None = None,
    term_errors: Mapping[str, tuple[str, ...]] | None = None,
) -> HotwordsCheckResult:
    sup_path = resolve_suppress_hotwords_path(env=env, hotwords_path=table.path)
    sup_exists = False
    sup_table: SuppressTable | None = None
    sup_warns: tuple[str, ...] = ()
    sup_conflicts: tuple[SuppressConflict, ...] = ()
    if sup_path is not None:
        sup_table = load_suppress_table(sup_path, env=env)
        if sup_table.exists or sup_table.has_read_error:
            sup_exists = sup_table.exists
            sup_warns = tuple(sup_table.diagnostic_warnings())
            if table.exists and not table.encoding_error:
                sup_conflicts = find_suppress_conflicts(
                    table, sup_table, raw_aliases_by_term=raw_aliases_by_term
                )
    return HotwordsCheckResult(
        table=table,
        parser_warnings=tuple(table.diagnostic_warnings()),
        write_errors=write_errors,
        write_warnings=write_warnings,
        term_lines=dict(term_lines) if term_lines else {},
        alias_lines=dict(alias_lines) if alias_lines else {},
        raw_aliases_by_term=dict(raw_aliases_by_term) if raw_aliases_by_term else {},
        canonical_display=dict(canonical_display) if canonical_display else {},
        term_errors=dict(term_errors) if term_errors else {},
        suppress_path=sup_path,
        suppress_exists=sup_exists,
        suppress_table=sup_table,
        suppress_warnings=sup_warns,
        suppress_conflicts=sup_conflicts,
    )


def check_hotwords_file(
    path_str: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> HotwordsCheckResult:
    """Run strict read-side + untruncated raw-line write-side validation and collect line occurrences."""
    table, raw_text = _load_hotwords_core(
        path_str,
        env=env,
        use_cache=False,
        strict_encoding=False,
    )
    if not table.exists and not table.file_warnings and table.path is not None:
        try:
            st_chk = os.lstat(table.path)
        except FileNotFoundError:
            st_chk = None
        except OSError as exc:
            err_msg = f"cannot stat hotwords file {table.path}: {exc}"
            table = HotwordsTable(path=table.path, exists=False, file_warnings=(err_msg,))
            return _build_check_result(table, env=env)
        if st_chk is not None and not stat.S_ISREG(st_chk.st_mode):
            err_msg = f"unsafe hotwords target (not a regular file): {table.path}"
            table = HotwordsTable(path=table.path, exists=False, file_warnings=(err_msg,))
            return _build_check_result(table, env=env)

    if raw_text is None:
        return _build_check_result(table, env=env)
    (
        write_errors,
        write_warnings,
        term_lines,
        alias_lines,
        raw_aliases_by_term,
        canonical_display,
        term_errors,
    ) = _scan_hotwords_raw_text(raw_text, table=table)
    return _build_check_result(
        table,
        env=env,
        write_errors=write_errors,
        write_warnings=write_warnings,
        term_lines=term_lines,
        alias_lines=alias_lines,
        raw_aliases_by_term=raw_aliases_by_term,
        canonical_display=canonical_display,
        term_errors=term_errors,
    )
