"""Stateless session data models, window title hint parsing, and refiner turn chunking."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re
from typing import Any, Sequence

from ._remote_probe import (
    DEFAULT_REFINER_CHUNK_CHARS,
    DEFAULT_REFINER_CONTEXT_MAX_CHARS,
    _FULL_UUID_RE,
    _HASH_TAG_RE,
    _PREFIXED_TAG_RE,
    _STRICT_UUID_RE,
    _infer_cli_word,
)
from .remote_foreground import (
    is_explicit_windows_shell_title,
    parse_window_host_tag,
    strip_host_tags_from_title,
    strip_window_title_prefixes,
)
from .workspace_ctx import SessionMatch

@dataclass(frozen=True)
class TitleHint:
    session_token: str
    is_full_uuid: bool
    cli: str | None = None
    explicit_cli: bool = False
    host_tag: str | None = None
    structured_cli_prefix: bool = False
    host_tag_ambiguous: bool = False
    is_truncated_uuid: bool = False


@dataclass
class SessionState:
    session_key: str
    cli: str
    session_id: str
    jsonl_path: str
    cwd: str = ""
    byte_offset: int = 0
    file_id: tuple[int, int] | None = None
    last_mtime_ns: int = 0
    last_ctime_ns: int = 0
    verified_stat: tuple[int, int, int, int, int] | None = None
    prefix_hasher: Any = field(
        default_factory=lambda: hashlib.blake2b(digest_size=16), repr=False
    )
    clean_turns: list[tuple[str, str]] = field(default_factory=list)
    generation: int = 0
    mc_rescue_len: int = 0
    mc_seed_len: int = 0
    codex_saw_item_completed: bool = False
    claude_just_compacted: bool = False
    claude_seen_audit_ids: set[str] = field(default_factory=set)
    replica_cursor: tuple[str, int] | None = None
    replica_turn_seqs: list[int] = field(default_factory=list)
    replica_entry_identities: tuple[tuple[int, str, int | None], ...] = ()
    replica_sealed_boundaries: list[int] = field(default_factory=list)
    replica_chunk_params: tuple[int, int] | None = None
    is_remote: bool = False
    host_name: str = ""
    remote_etag: str = ""
    remote_applied_gen: int = 0
    remote_protocol_version: int = 0
    remote_max_chars: int = 0
    remote_evicted_chunks: int = 0
    remote_compaction_count: int = 0
    remote_git_status: str = ""
    remote_git_hotwords: list[str] = field(default_factory=list)
    remote_repo_files: list[str] = field(default_factory=list)
    remote_shallow_files: list[str] = field(default_factory=list)
    remote_skill_names: list[str] = field(default_factory=list)
    matched_by: str = ""
    cold_start_prior_eligible: bool = True
    cold_start_prior_checked: bool = False
    cold_start_prior_hotwords_checked: bool = False
    cold_start_prior_chunk: str = ""
    cold_start_prior_hotwords: tuple[str, ...] = ()
    cold_start_prior_cwd: str = ""
    cold_start_prior_retired: bool = False
    cold_start_prior_needs_retry: bool = False
    cold_start_prior_retry_after: float = 0.0
    cold_start_prior_retry_count: int = 0
    cold_start_prior_retry_cwd: str = ""


@dataclass(frozen=True)
class SessionSnapshot:
    match: SessionMatch
    clean_turns: tuple[tuple[str, str], ...]
    generation: int
    git_status: str
    hotwords: tuple[str, ...]
    byte_offset: int
    prior_hotwords_used: bool = False
    cold_start_prior_eligible: bool = True

    @property
    def session_key(self) -> str:
        return self.match.session_key

    @property
    def state_key(self) -> str:
        return self.match.state_key

    def format_dialog(self, max_chars: int = 16000) -> str:
        return format_turns_text(self.clean_turns, max_chars=max_chars)


# ---------------------------------------------------------------------------
# Window title hint parsing
# ---------------------------------------------------------------------------

_infer_cli_word_from_title = _infer_cli_word
_STRUCTURED_CLI_PREFIX_RE = re.compile(
    r"^(?:\[\d+/\d+\]\s*)?(?:[^\w\s]\s*)*"
    r"(?:(claude\s+code)(?=$|\s*[·|:]|\s+[\-–—]\s+|\s+\[)"
    r"|(agy|antigravity|claude|codex)(?:\s*[·|:]|\s+[\-–—]\s+|\s+\[))",
    re.IGNORECASE,
)


def _infer_structured_cli_prefix(title: str) -> str | None:
    """Return canonical CLI name only when ``title`` begins with a structured CLI prefix."""
    body = strip_window_title_prefixes(title)
    m = _STRUCTURED_CLI_PREFIX_RE.match(body)
    if not m:
        return None
    if m.group(1):
        return "claude"
    w = m.group(2).lower()
    return "agy" if w == "antigravity" else w


def parse_window_title_hint(window_title: str) -> TitleHint | None:
    """Extract O(1) session tag or Codex UUID from foreground terminal window title."""
    if not window_title or not window_title.strip():
        return None
    if is_explicit_windows_shell_title(window_title):
        return None

    host_tag, host_ambiguous, host_malformed = parse_window_host_tag(window_title)
    is_host_ambiguous = bool(host_ambiguous or host_malformed)
    clean_title = strip_host_tags_from_title(window_title)

    prefixed_matches = list(_PREFIXED_TAG_RE.finditer(clean_title))
    if prefixed_matches:
        m = prefixed_matches[-1]
        cli = m.group(1).lower()
        tok = m.group(2).lower()
        return TitleHint(
            session_token=tok,
            is_full_uuid=bool(_STRICT_UUID_RE.match(tok)),
            cli=cli,
            explicit_cli=True,
            host_tag=host_tag,
            structured_cli_prefix=True,
            host_tag_ambiguous=is_host_ambiguous,
        )

    hash_matches = list(_HASH_TAG_RE.finditer(clean_title))
    if hash_matches:
        tok = hash_matches[-1].group(1).lower()
        structured_cli = _infer_structured_cli_prefix(clean_title)
        return TitleHint(
            session_token=tok,
            is_full_uuid=bool(_STRICT_UUID_RE.match(tok)),
            cli=structured_cli or _infer_cli_word_from_title(clean_title),
            explicit_cli=False,
            host_tag=host_tag,
            structured_cli_prefix=bool(structured_cli),
            host_tag_ambiguous=is_host_ambiguous,
        )

    # Bare UUIDs (full 36-char or arbitrary truncated prefixes starting at `8-4-4-` + >=1 hex)
    # adjacent to path separators or identifier chars are excluded by _FULL_UUID_RE so directory
    # segments like `/mnt/<uuid>` or `C:\work\<uuid>` fall back to title comparison.
    uuid_matches = list(_FULL_UUID_RE.finditer(clean_title))
    if uuid_matches:
        tok = uuid_matches[-1].group(1).rstrip("-").lower()
        is_full = bool(_STRICT_UUID_RE.match(tok))
        structured_cli = _infer_structured_cli_prefix(clean_title)
        return TitleHint(
            session_token=tok,
            is_full_uuid=is_full,
            cli=structured_cli or _infer_cli_word_from_title(clean_title) or "codex",
            explicit_cli=False,
            host_tag=host_tag,
            structured_cli_prefix=bool(structured_cli),
            host_tag_ambiguous=is_host_ambiguous,
            is_truncated_uuid=not is_full,
        )

    return None


@dataclass(frozen=True, slots=True)
class RouteEvidence:
    """Same-pass local routing evidence emitted by ``resolve_session`` / ``sync_session``."""

    remote_vetoed: bool = False
    target_drifted: bool = False
    resolved_cwd: str = ""
    tmux_pane_cwd: str = ""
    focus_id: str = ""
    matched_pid: int = 0
    zero_turn_cli: str = ""
    zero_turn_pid: int = 0
    zero_turn_proc_start: float = 0.0
    zero_turn_ambiguous: bool = False


# ---------------------------------------------------------------------------
# Turn formatting & refiner chunking
# ---------------------------------------------------------------------------

def format_turns_text(turns: Sequence[tuple[str, str]], max_chars: int = 16000) -> str:
    if not turns or max_chars <= 0:
        return ""
    blocks: list[str] = []
    total = 0
    for role, text in reversed(turns):
        tag = "User" if role == "user" else "Assistant"
        entry = f"[{tag}]\n{text}"
        if total + len(entry) + 2 > max_chars:
            rem = max_chars - total - len(f"[{tag}]\n") - 2
            if rem > 80:
                blocks.append(f"[{tag}]\n{text[-rem:]}")
            break
        blocks.append(entry)
        total += len(entry) + 2
    blocks.reverse()
    return "\n\n".join(blocks)


def _resolve_refiner_chunk_params(
    max_chars: int,
    chunk_chars: int | None,
) -> tuple[int, int]:
    default_chunk = (
        DEFAULT_REFINER_CHUNK_CHARS
        if max_chars == DEFAULT_REFINER_CONTEXT_MAX_CHARS
        else max_chars // 4
    )
    target_chunk = max(256, default_chunk) if chunk_chars is None else int(chunk_chars)
    eff_chunk = max(256, min(target_chunk, max(256, max_chars // 2)))
    return max_chars, eff_chunk


def _format_refiner_turn_entry(role: str, text: str, max_chars: int) -> str:
    tag = "Speaker" if role == "user" else "CLI Agent"
    prefix = f"[{tag}]\n"
    entry = f"{prefix}{text}"
    if len(entry) > max_chars:
        rem = max(0, max_chars - len(prefix))
        return f"{prefix}{text[-rem:]}" if rem > 0 else prefix.rstrip()
    return entry


def compute_sealed_turn_boundaries(
    turns: Sequence[tuple[str, str]],
    *,
    max_chars: int = DEFAULT_REFINER_CONTEXT_MAX_CHARS,
    chunk_chars: int | None = None,
    existing_boundaries: Sequence[int] = (),
) -> list[int]:
    """Return monotonic turn-index cut points separating sealed chunks from the open tail."""
    n_turns = len(turns)
    if n_turns == 0 or max_chars <= 0:
        return []
    _, eff_chunk = _resolve_refiner_chunk_params(max_chars, chunk_chars)
    boundaries: list[int] = []
    prev_b = 0
    for b in existing_boundaries:
        if prev_b < b <= n_turns:
            boundaries.append(b)
            prev_b = b
    cur_len = 0
    has_cur = False
    for idx in range(prev_b, n_turns):
        role, text = turns[idx]
        entry = _format_refiner_turn_entry(role, text, max_chars)
        sep = 2 if has_cur else 0
        if has_cur and cur_len + sep + len(entry) > eff_chunk:
            boundaries.append(idx)
            cur_len = len(entry)
        else:
            cur_len += sep + len(entry)
            has_cur = True
    return boundaries


def chunk_turns_for_refiner(
    turns: Sequence[tuple[str, str]],
    *,
    max_chars: int = DEFAULT_REFINER_CONTEXT_MAX_CHARS,
    chunk_chars: int | None = None,
    sealed_boundaries: Sequence[int] = (),
) -> list[str]:
    """Pack turns into deterministic fixed-boundary text chunks with ~1/4-window eviction.

    Chunks are anchored from ``turns[0]`` forward (~1/4 of ``max_chars`` by default, e.g. 50K
    for 200K) and evicted in whole-chunk steps once ``max_chars`` is exceeded, keeping the
    remaining ~3/4 prefix byte-identical across subsequent turns. When ``sealed_boundaries`` is
    supplied (e.g. Grok Bot streaming replicas), already-sealed prefix chunks keep their exact
    cut points and are never reopened even if a later turn in the open tail shrinks.
    Uses third-party transcript labels (``[Speaker]`` / ``[CLI Agent]``) rather than
    ``[Assistant]`` so Stage 2 refiners do not mistake downstream agent turns for their own.
    """
    if not turns or max_chars <= 0:
        return []
    _, eff_chunk = _resolve_refiner_chunk_params(max_chars, chunk_chars)
    chunks: list[str] = []
    n_turns = len(turns)
    start_idx = 0
    for b in sealed_boundaries:
        if start_idx < b <= n_turns:
            seg = [
                _format_refiner_turn_entry(role, text, max_chars)
                for role, text in turns[start_idx:b]
            ]
            chunks.append("\n\n".join(seg))
            start_idx = b
    cur: list[str] = []
    cur_len = 0
    for role, text in turns[start_idx:]:
        entry = _format_refiner_turn_entry(role, text, max_chars)
        sep = 2 if cur else 0
        if cur and cur_len + sep + len(entry) > eff_chunk:
            chunks.append("\n\n".join(cur))
            cur = [entry]
            cur_len = len(entry)
        else:
            cur.append(entry)
            cur_len += sep + len(entry)
    if cur:
        chunks.append("\n\n".join(cur))

    kept: list[str] = []
    total = 0
    for ch in reversed(chunks):
        sep = 2 if kept else 0
        if kept and total + sep + len(ch) > max_chars:
            break
        if not kept and len(ch) > max_chars:
            kept.append(ch[-max_chars:])
            break
        kept.append(ch)
        total += sep + len(ch)
    kept.reverse()
    return kept
