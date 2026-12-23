#!/usr/bin/env python3
"""Local state store, locking, schema validation, reconciliation, and atomic persistence
for ``hotwords-review.json`` (v1).

Privacy invariant:
  ``hotwords-review.json`` stores ONLY structured candidate terms/aliases,
  whitelisted ``reason_codes``, short redacted evidence pointers, cursors,
  12-char event hashes, and an optional short redacted top-level ``local_note``
  for user-approved host/workflow preferences. Free-text AI ``reason`` strings
  and raw user utterances are strictly forbidden on disk.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
import unicodedata
from typing import Any, Iterator, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[4]
_REPO_SRC = _REPO_ROOT / "src"
if not (_REPO_SRC / "agent_voice_input" / "hotwords.py").is_file():
    raise RuntimeError(f"repository source not found under {_REPO_SRC}")
if not sys.path or sys.path[0] != str(_REPO_SRC):
    sys.path.insert(0, str(_REPO_SRC))

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input._vendor.py_zerokit.atomic_io import atomic_write_bytes  # noqa: E402
from agent_voice_input.config import ConfigError, redact_secrets, resolve_app_home_dir  # noqa: E402
from agent_voice_input.hotwords import (  # noqa: E402
    HotwordsTable,
    SuppressTable,
    _ensure_hotwords_parent_dirs,
    _read_bounded_fd,
)
from agent_voice_input.hotwords_edit import hotwords_edit_lock  # noqa: E402

REVIEW_SCHEMA_VERSION: int = 1
REVIEW_STATE_FILENAME: str = "hotwords-review.json"
REVIEW_STATE_MAX_BYTES: int = 2 * 1024 * 1024  # 2 MiB (independent of 256 KiB personal.txt cap)

DEFAULT_COLD_RESCAN_DAYS: int = 30
CURSOR_OVERLAP_HOURS: int = 48

SEEN_EVENTS_TTL_DAYS: int = 45
SEEN_EVENTS_MAX_TOTAL: int = 20_000
SEEN_EVENTS_PROTECTED_RECENT_DAYS: int = 3  # >= 48h overlap window + timezone margin

WATCHLIST_MAX_ITEMS: int = 400
WATCHLIST_DECAY_DAYS: int = 60
WATCHLIST_MAX_DAYS: int = 12
WATCHLIST_MAX_EVIDENCE_REFS: int = 5
WATCHLIST_MAX_REVERT_REFS: int = 5
DEFER_COOLDOWN_DAYS: int = 14

PENDING_PROPOSAL_MAX_ITEMS: int = 40
LOCAL_NOTE_MAX_CHARS: int = 500

ALLOWED_SOURCES: frozenset[str] = frozenset({"transcripts", "agy", "codex", "claude"})
ALLOWED_OPS: frozenset[str] = frozenset({
    "add_term",
    "add_alias",
    "remove_term",
    "remove_alias",
    "pin",
    "unpin",
    "reposition",
})
ALLOWED_TIER_HINTS: frozenset[str] = frozenset({"pinned", "aliased", "plain", ""})
ALLOWED_REASON_CODES: frozenset[str] = frozenset({
    "draft_final_diff",
    "user_correction",
    "assistant_echo",
    "user_revert",
    "semantic_domain_term",
    "multi_day",
    "cross_host",
    "budget_pressure_dormant",
    "conflict_with_suppress",
})

REASON_CODE_TEMPLATES: dict[str, str] = {
    "draft_final_diff": "转录初稿与精修终稿存在词级纠偏差异",
    "user_correction": "用户对话上下文存在明确改口或自纠信号",
    "assistant_echo": "助手末条实质回复对语音误听做了对齐确认",
    "user_revert": "检测到用户粘贴后手动改回的反向证据",
    "semantic_domain_term": "去噪纯用户发言中高频复现的个人领域专名",
    "multi_day": "跨多日独立复现",
    "cross_host": "跨多台主机语料复现",
    "budget_pressure_dormant": "高水位预算压力下的长期零命中沉睡词复核",
    "conflict_with_suppress": "与 suppress.txt 存在规则冲突需人工拍板",
}

_SOURCE_SHORT_TAG: dict[str, str] = {
    "transcripts": "tr",
    "transcript": "tr",
    "agy": "agy",
    "codex": "codex",
    "claude": "claude",
}

_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HOST_SANITIZE_RE = re.compile(r"[^a-z0-9_-]+")
_FORBIDDEN_FREETEXT_KEYS: frozenset[str] = frozenset({
    "reason",
    "reason_text",
    "explanation",
    "note",
    "notes",
    "local_note",
    "snippet",
    "excerpt",
    "quote",
    "raw_text",
})

ALLOWED_WATCHLIST_KINDS: frozenset[str] = frozenset({
    "term",
    "alias",
    "remove_term",
    "remove_alias",
    "pin",
    "unpin",
    "reposition",
})

_MUTUALLY_EXCLUSIVE_TERM_OPS: tuple[tuple[str, str], ...] = (
    ("add_term", "remove_term"),
    ("pin", "unpin"),
    ("remove_term", "add_alias"),
    ("remove_term", "remove_alias"),
    ("remove_term", "pin"),
    ("remove_term", "unpin"),
    ("remove_term", "reposition"),
)
_MUTUALLY_EXCLUSIVE_ALIAS_OPS: tuple[tuple[str, str], ...] = (
    ("add_alias", "remove_alias"),
)


def watchlist_kind_for_op(op: str) -> str:
    if op == "add_term":
        return "term"
    if op == "add_alias":
        return "alias"
    return op


def op_for_watchlist_kind(kind: str) -> str:
    if kind == "term":
        return "add_term"
    if kind == "alias":
        return "add_alias"
    return kind


class ReviewStateError(RuntimeError):
    """Base error for fail-closed ``hotwords-review.json`` operations."""


class ReviewStateSchemaError(ReviewStateError):
    """Raised when ``schema_version`` is unsupported or non-integer (never overwritten)."""


class ReviewStateCorruptError(ReviewStateError):
    """Raised when ``hotwords-review.json`` has corrupt JSON or malformed structure."""


class SeenEventsOverflowError(ReviewStateError):
    """Raised when protected recent-window ``seen_events`` alone exceeds the 20,000 hard cap."""


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def format_iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


def parse_iso_utc(raw: str) -> datetime.datetime | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    norm = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(datetime.timezone.utc)


def _is_valid_ymd(val: Any) -> bool:
    if not isinstance(val, str) or not _YMD_RE.fullmatch(val):
        return False
    try:
        datetime.date.fromisoformat(val)
        return True
    except ValueError:
        return False


def normalize_host_label(host: str) -> str:
    cleaned = _HOST_SANITIZE_RE.sub("-", (host or "").strip().lower()).strip("-")
    return cleaned or "local"


def make_cursor_key(host: str, source: str) -> str:
    src = source.strip().lower()
    if src == "transcript":
        src = "transcripts"
    return f"{normalize_host_label(host)}:{src}"


def make_event_hash(host: str, source: str, stable_event_id: str) -> str:
    src = "transcripts" if source == "transcript" else source.strip().lower()
    raw = f"{normalize_host_label(host)}|{src}|{stable_event_id}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:12]


def make_evidence_ref(source: str, host: str, ymd: str, stable_event_id: str) -> str:
    tag = _SOURCE_SHORT_TAG.get(source.strip().lower(), source.strip().lower()[:6] or "ev")
    h = normalize_host_label(host)
    short = hashlib.sha1(f"{tag}|{h}|{ymd}|{stable_event_id}".encode("utf-8", "ignore")).hexdigest()[:8]
    return f"{tag}:{h}:{ymd}:{short}"


def make_watchlist_key(kind: str, canonical: str, wrong: str = "") -> str:
    """Collision-free tuple-hash watchlist key (immune to ``|`` inside hotwords)."""
    k = kind.strip().lower()
    payload = json.dumps([k, canonical.strip().lower(), wrong.strip().lower()], ensure_ascii=False)
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]
    return f"{k}:{digest}"


def resolve_review_state_path(env: Mapping[str, str] | None = None) -> Path:
    app_home = resolve_app_home_dir(env)
    if app_home is None:
        raise ReviewStateError("cannot resolve AGENT_VOICE_INPUT_HOME or HOME for hotwords-review.json")
    return app_home / REVIEW_STATE_FILENAME


def empty_review_state(*, now: datetime.datetime | None = None) -> dict[str, Any]:
    now_dt = now or utc_now()
    return {
        "schema_version": REVIEW_SCHEMA_VERSION,
        "updated_at": format_iso_utc(now_dt),
        "cursors": {},
        "seen_events": {},
        "term_first_known": {},
        "watchlist": {},
        "pending_proposal": None,
    }


def render_reason_summary(item: Mapping[str, Any]) -> str:
    """Deterministically render a Chinese explanation from structured codes & counts only."""
    codes = [c for c in (item.get("reason_codes") or ()) if c in REASON_CODE_TEMPLATES]
    parts = [REASON_CODE_TEMPLATES[c] for c in codes]
    days = item.get("days") or []
    hosts = item.get("hosts") or []
    sources = item.get("sources") or []
    ev_n = int(item.get("independent_events") or len(item.get("evidence_refs") or []) or len(days))
    rev_n = len(item.get("revert_refs") or [])
    meta_bits: list[str] = []
    if days:
        meta_bits.append(f"{len(days)} 天（{days[0]}..{days[-1]}）" if len(days) > 1 else f"1 天（{days[0]}）")
    if ev_n:
        meta_bits.append(f"{ev_n} 次独立事件")
    if hosts:
        meta_bits.append(f"主机 {'/'.join(hosts)}")
    if sources:
        meta_bits.append(f"来源 {'/'.join(sources)}")
    if rev_n:
        meta_bits.append(f"反证 {rev_n} 条")
    if item.get("conflict"):
        meta_bits.append("存在互斥提案冲突")
    summary = "；".join(parts) if parts else "结构化热词维护建议"
    if meta_bits:
        return f"{summary}（{'，'.join(meta_bits)}）"
    return summary


# ---------------------------------------------------------------------------
# Locking (zero .lock files; strict outer <app_home> -> inner realpath(hotwords/))
# ---------------------------------------------------------------------------

def _ensure_dir_0700(dir_path: Path) -> Path:
    try:
        st = os.lstat(dir_path)
    except FileNotFoundError:
        try:
            _os_compat.mkdir_private(dir_path, 0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise ReviewStateError(f"cannot create private directory {dir_path}: {exc}") from None
        return Path(os.path.realpath(str(dir_path)))
    except OSError as exc:
        raise ReviewStateError(f"cannot inspect directory {dir_path}: {exc}") from None
    if stat.S_ISLNK(st.st_mode):
        real_p = Path(os.path.realpath(str(dir_path)))
        if not real_p.is_dir():
            raise ReviewStateError(f"directory symlink target is not a directory: {dir_path}")
        return real_p
    if not stat.S_ISDIR(st.st_mode):
        raise ReviewStateError(f"expected directory, found non-directory: {dir_path}")
    return Path(os.path.realpath(str(dir_path)))


@contextmanager
def app_home_lock(app_home: Path) -> Iterator[None]:
    """Acquire exclusive directory mutex on ``realpath(app_home)`` (POSIX dir-fd flock; Windows sidecar lock)."""
    real_home = _ensure_dir_0700(app_home)
    with _os_compat.acquire_dir_lock(
        real_home,
        blocking=True,
        open_error_factory=lambda exc: ReviewStateError(
            f"cannot open app_home directory for locking {real_home}: {exc}"
        ),
    ):
        yield


@contextmanager
def review_and_hotwords_lock(
    app_home: Path,
    hotwords_target: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Iterator[None]:
    """Acquire locks in strict global order: outer ``<app_home>`` -> inner ``realpath(hotwords/)``.

    If both paths resolve to the same ``(st_dev, st_ino)``, locks only once.
    Callers MUST NOT invoke public ``add_hotwords``/``remove_hotwords`` inside this lock;
    use ``replace_hotwords_file_if_unchanged(..., already_locked=True)`` instead.
    """
    with app_home_lock(app_home):
        try:
            _ensure_hotwords_parent_dirs(hotwords_target, env=env, create=True)
        except ConfigError as exc:
            raise ReviewStateError(str(exc)) from None
        home_st = os.stat(os.path.realpath(str(app_home)))
        hw_parent_real = os.path.realpath(str(hotwords_target.parent))
        hw_st = os.stat(hw_parent_real)
        if (home_st.st_dev, home_st.st_ino) == (hw_st.st_dev, hw_st.st_ino):
            yield
            return
        with hotwords_edit_lock(hotwords_target, env=env):
            yield


# ---------------------------------------------------------------------------
# Strict Schema Validation, Fail-Closed Load, and Dedicated 2 MiB Atomic Write
# ---------------------------------------------------------------------------

def _assert_no_freetext_keys(
    obj: Mapping[str, Any],
    ctx: str,
    *,
    allow_local_note: bool = False,
) -> None:
    for bad in _FORBIDDEN_FREETEXT_KEYS:
        if allow_local_note and bad == "local_note":
            continue
        if bad in obj and obj[bad] not in (None, "", []):
            raise ReviewStateCorruptError(f"{ctx} contains forbidden free-text field {bad!r}")


def _assert_no_freetext_keys_recursive(obj: Any, ctx: str) -> None:
    if isinstance(obj, Mapping):
        _assert_no_freetext_keys(obj, ctx)
        for k, v in obj.items():
            if isinstance(v, (Mapping, list)):
                _assert_no_freetext_keys_recursive(v, f"{ctx}.{k}")
    elif isinstance(obj, list):
        for idx, elem in enumerate(obj):
            if isinstance(elem, (Mapping, list)):
                _assert_no_freetext_keys_recursive(elem, f"{ctx}[{idx}]")


def _validate_reason_codes(val: Any, ctx: str) -> list[str]:
    if not isinstance(val, list) or any(not isinstance(x, str) or x not in ALLOWED_REASON_CODES for x in val):
        raise ReviewStateCorruptError(f"{ctx}.reason_codes must be a list of whitelisted codes")
    return list(dict.fromkeys(val))


def _validate_str_list(val: Any, ctx: str) -> list[str]:
    if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
        raise ReviewStateCorruptError(f"{ctx} must be a list of strings")
    return list(val)


def _has_disallowed_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" and ch not in ("\n", "\t") for ch in text)


def validate_local_note(val: Any) -> str:
    """Validate top-level ``local_note`` when present in ``hotwords-review.json``."""
    if not isinstance(val, str):
        raise ReviewStateCorruptError("hotwords-review.json 'local_note' must be a string")
    if _has_disallowed_control_chars(val):
        raise ReviewStateCorruptError("hotwords-review.json 'local_note' contains disallowed control characters")
    if len(val) > LOCAL_NOTE_MAX_CHARS:
        raise ReviewStateCorruptError(
            f"hotwords-review.json 'local_note' exceeds {LOCAL_NOTE_MAX_CHARS} chars"
        )
    return val


def get_local_note(state: Mapping[str, Any]) -> str:
    """Read optional top-level ``local_note`` (returns ``""`` only when the key is absent)."""
    if "local_note" not in state:
        return ""
    return validate_local_note(state["local_note"])


def sanitize_local_note(raw: Any, *, env: Mapping[str, str] | None = None) -> str:
    """Normalize, redact secrets, and enforce length bounds on a user-approved ``local_note``."""
    if not isinstance(raw, str):
        raise ReviewStateError("local_note must be a string")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    if _has_disallowed_control_chars(normalized):
        raise ReviewStateError("local_note contains disallowed control characters")
    cleaned = normalized.strip()
    redacted = redact_secrets(cleaned, env=env).strip()
    if len(redacted) > LOCAL_NOTE_MAX_CHARS:
        raise ReviewStateError(
            f"local_note exceeds {LOCAL_NOTE_MAX_CHARS} chars ({len(redacted)} given)"
        )
    return redacted


def validate_review_state_dict(data: Any) -> dict[str, Any]:
    """Strictly validate ``hotwords-review.json`` v1 structure and privacy constraints."""
    if not isinstance(data, dict):
        raise ReviewStateCorruptError("hotwords-review.json root must be a JSON object")

    sv = data.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, int):
        raise ReviewStateSchemaError(
            f"unsupported non-integer schema_version {sv!r} in hotwords-review.json (refusing to overwrite)"
        )
    if sv < REVIEW_SCHEMA_VERSION or sv > REVIEW_SCHEMA_VERSION:
        raise ReviewStateSchemaError(
            f"unsupported schema_version={sv} in hotwords-review.json (expected {REVIEW_SCHEMA_VERSION}; refusing to overwrite)"
        )

    _assert_no_freetext_keys(data, "hotwords-review.json", allow_local_note=True)
    if "local_note" in data:
        validate_local_note(data["local_note"])

    updated_at = data.get("updated_at")
    if not isinstance(updated_at, str) or parse_iso_utc(updated_at) is None:
        raise ReviewStateCorruptError("hotwords-review.json 'updated_at' must be a timezone-aware ISO-8601 string")

    cursors = data.get("cursors")
    if not isinstance(cursors, dict):
        raise ReviewStateCorruptError("hotwords-review.json 'cursors' must be an object")
    for k, v in cursors.items():
        if not isinstance(k, str) or ":" not in k or not isinstance(v, str) or parse_iso_utc(v) is None:
            raise ReviewStateCorruptError(f"invalid cursor entry {k!r}: {v!r}")
        _, c_src = k.split(":", 1)
        if c_src not in ALLOWED_SOURCES:
            raise ReviewStateCorruptError(f"invalid cursor source in {k!r} (allowed: {sorted(ALLOWED_SOURCES)})")

    seen_events = data.get("seen_events")
    if not isinstance(seen_events, dict):
        raise ReviewStateCorruptError("hotwords-review.json 'seen_events' must be an object")
    for ymd, hashes in seen_events.items():
        if not _is_valid_ymd(ymd):
            raise ReviewStateCorruptError(f"invalid seen_events date key {ymd!r}")
        if not isinstance(hashes, list) or any(not isinstance(h, str) or not (8 <= len(h) <= 16) for h in hashes):
            raise ReviewStateCorruptError(f"invalid seen_events hash list under {ymd!r}")

    tfk = data.get("term_first_known")
    if not isinstance(tfk, dict):
        raise ReviewStateCorruptError("hotwords-review.json 'term_first_known' must be an object")
    for k, v in tfk.items():
        if not isinstance(k, str) or not k.strip() or not _is_valid_ymd(v):
            raise ReviewStateCorruptError(f"invalid term_first_known entry {k!r}: {v!r}")

    watchlist = data.get("watchlist")
    if not isinstance(watchlist, dict):
        raise ReviewStateCorruptError("hotwords-review.json 'watchlist' must be an object")
    for wk, entry in watchlist.items():
        if not isinstance(wk, str) or not isinstance(entry, dict):
            raise ReviewStateCorruptError(f"invalid watchlist entry {wk!r}")
        _assert_no_freetext_keys_recursive(entry, f"watchlist[{wk!r}]")
        if entry.get("kind") not in ALLOWED_WATCHLIST_KINDS:
            raise ReviewStateCorruptError(f"watchlist[{wk!r}].kind invalid: {entry.get('kind')!r}")
        if not isinstance(entry.get("canonical"), str) or not entry["canonical"].strip():
            raise ReviewStateCorruptError(f"watchlist[{wk!r}].canonical must be a non-empty string")
        if not isinstance(entry.get("wrong", ""), str):
            raise ReviewStateCorruptError(f"watchlist[{wk!r}].wrong must be a string")
        for df in ("first_seen", "last_seen"):
            if not _is_valid_ymd(entry.get(df)):
                raise ReviewStateCorruptError(f"watchlist[{wk!r}].{df} must be YYYY-MM-DD")
        days = _validate_str_list(entry.get("days"), f"watchlist[{wk!r}].days")
        if any(not _is_valid_ymd(d) for d in days):
            raise ReviewStateCorruptError(f"watchlist[{wk!r}].days contains invalid date")
        _validate_str_list(entry.get("hosts", []), f"watchlist[{wk!r}].hosts")
        _validate_str_list(entry.get("sources", []), f"watchlist[{wk!r}].sources")
        _validate_reason_codes(entry.get("reason_codes", []), f"watchlist[{wk!r}]")
        _validate_str_list(entry.get("evidence_refs", []), f"watchlist[{wk!r}].evidence_refs")
        _validate_str_list(entry.get("revert_refs", []), f"watchlist[{wk!r}].revert_refs")
        for opt_d in ("deferred_at", "deferred_until"):
            dv = entry.get(opt_d)
            if dv is not None and not _is_valid_ymd(dv):
                raise ReviewStateCorruptError(f"watchlist[{wk!r}].{opt_d} must be null or YYYY-MM-DD")

    pending = data.get("pending_proposal")
    if pending is not None:
        if not isinstance(pending, dict):
            raise ReviewStateCorruptError("hotwords-review.json 'pending_proposal' must be null or object")
        _assert_no_freetext_keys_recursive(pending, "pending_proposal")
        if not isinstance(pending.get("proposal_id"), str) or not pending["proposal_id"].strip():
            raise ReviewStateCorruptError("pending_proposal.proposal_id must be a non-empty string")
        for ts_f in ("created_at", "updated_at"):
            if not isinstance(pending.get(ts_f), str) or parse_iso_utc(pending[ts_f]) is None:
                raise ReviewStateCorruptError(f"pending_proposal.{ts_f} must be timezone-aware ISO-8601")
        win = pending.get("window")
        if not isinstance(win, dict):
            raise ReviewStateCorruptError("pending_proposal.window must be an object")
        if "next_item_seq" in pending:
            nis = pending["next_item_seq"]
            if isinstance(nis, bool) or not isinstance(nis, int) or nis < 1:
                raise ReviewStateCorruptError("pending_proposal.next_item_seq must be a positive integer")
        items = pending.get("items")
        if not isinstance(items, list):
            raise ReviewStateCorruptError("pending_proposal.items must be a list")
        for idx, it in enumerate(items):
            if not isinstance(it, dict):
                raise ReviewStateCorruptError(f"pending_proposal.items[{idx}] must be an object")
            _assert_no_freetext_keys(it, f"pending_proposal.items[{idx}]")
            if not isinstance(it.get("id"), str) or not it["id"].strip():
                raise ReviewStateCorruptError(f"pending_proposal.items[{idx}].id must be non-empty string")
            if it.get("op") not in ALLOWED_OPS:
                raise ReviewStateCorruptError(f"pending_proposal.items[{idx}].op invalid: {it.get('op')!r}")
            if not isinstance(it.get("canonical"), str) or not it["canonical"].strip():
                raise ReviewStateCorruptError(f"pending_proposal.items[{idx}].canonical invalid")
            if not isinstance(it.get("wrong", ""), str):
                raise ReviewStateCorruptError(f"pending_proposal.items[{idx}].wrong must be string")
            if it.get("tier_hint", "") not in ALLOWED_TIER_HINTS:
                raise ReviewStateCorruptError(f"pending_proposal.items[{idx}].tier_hint invalid")
            _validate_reason_codes(it.get("reason_codes", []), f"pending_proposal.items[{idx}]")
            id_days = _validate_str_list(it.get("days", []), f"pending_proposal.items[{idx}].days")
            if any(not _is_valid_ymd(d) for d in id_days):
                raise ReviewStateCorruptError(f"pending_proposal.items[{idx}].days contains invalid date")
            _validate_str_list(it.get("hosts", []), f"pending_proposal.items[{idx}].hosts")
            _validate_str_list(it.get("sources", []), f"pending_proposal.items[{idx}].sources")
            _validate_str_list(it.get("evidence_refs", []), f"pending_proposal.items[{idx}].evidence_refs")
            _validate_str_list(it.get("revert_refs", []), f"pending_proposal.items[{idx}].revert_refs")

    return data


def load_review_state(
    path: Path,
    *,
    reset_corrupt: bool = False,
    now: datetime.datetime | None = None,
) -> tuple[dict[str, Any], bool]:
    """Load and validate ``hotwords-review.json`` with fail-closed semantics.

    Returns ``(state_dict, existed_on_disk)``.
    - Missing file -> empty v1 state (cold 30-day rescan).
    - Symlink / non-regular / oversized (> 2 MiB) / I/O error / unsupported ``schema_version``
      -> ALWAYS raises ``ReviewStateError`` (even when ``reset_corrupt=True``).
    - Corrupt JSON or invalid nested v1 structure -> raises ``ReviewStateCorruptError``
      unless ``reset_corrupt=True`` (in which case returns fresh empty v1 state in memory).
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return empty_review_state(now=now), False
    except OSError as exc:
        raise ReviewStateError(f"cannot stat review state {path}: {exc}") from None

    if stat.S_ISLNK(st.st_mode):
        raise ReviewStateError(f"refusing to read hotwords-review.json through symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ReviewStateError(f"unsafe hotwords-review.json target (not a regular file): {path}")

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    binary = getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(path), os.O_RDONLY | nofollow | nonblock | binary)
    except OSError as exc:
        raise ReviewStateError(f"cannot open review state {path}: {exc}") from None

    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ReviewStateError(f"unsafe hotwords-review.json target (not a regular file): {path}")
        raw_bytes = _read_bounded_fd(fd, REVIEW_STATE_MAX_BYTES + 1)
    except OSError as exc:
        raise ReviewStateError(f"cannot read review state {path}: {exc}") from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if len(raw_bytes) > REVIEW_STATE_MAX_BYTES:
        raise ReviewStateError(
            f"hotwords-review.json exceeds {REVIEW_STATE_MAX_BYTES // (1024 * 1024)} MiB limit: {path}"
        )

    try:
        decoded = raw_bytes.decode("utf-8")
        parsed = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        if reset_corrupt:
            return empty_review_state(now=now), True
        raise ReviewStateCorruptError(
            f"corrupt hotwords-review.json ({path}): {exc}. "
            "Confirm discarding unreviewed pending_proposal / defer cooldowns / local_note, then delete this file or pass --reset-corrupt to rebuild via 30-day rescan."
        ) from None

    try:
        validated = validate_review_state_dict(parsed)
    except ReviewStateSchemaError:
        # Unsupported or non-integer schema_version is ALWAYS fail-closed, never silently overwritten
        raise
    except ReviewStateCorruptError as exc:
        if reset_corrupt:
            return empty_review_state(now=now), True
        raise ReviewStateCorruptError(
            f"{exc}. Confirm discarding unreviewed pending_proposal / defer cooldowns / local_note, "
            "then delete hotwords-review.json or pass --reset-corrupt to rebuild."
        ) from None

    return validated, True


def atomic_write_review_state(path: Path, state: dict[str, Any]) -> None:
    """Dedicated 2 MiB, 0600, O_NOFOLLOW, fsync + os.replace + dir fsync writer for ``hotwords-review.json``."""
    validate_review_state_dict(state)
    payload = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(payload) > REVIEW_STATE_MAX_BYTES:
        raise ReviewStateError(
            f"hotwords-review.json payload ({len(payload)} bytes) exceeds {REVIEW_STATE_MAX_BYTES} byte limit"
        )

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise ReviewStateError(f"cannot inspect review state target {path}: {exc}") from None

    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ReviewStateError(f"refusing to overwrite symlink hotwords-review.json: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise ReviewStateError(f"unsafe hotwords-review.json target (not a regular file): {path}")

    _ensure_dir_0700(path.parent)
    if _os_compat.is_windows():
        _atomic_write_private_windows_bytes(path, payload)
    else:
        atomic_write_bytes(path, payload, mode=0o600)


def _atomic_write_private_windows_bytes(path: Path, payload: bytes) -> None:
    """Atomically write ``payload`` on Windows, locking down the temp file DACL BEFORE writing bytes."""
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(str(tmp_path), flags, 0o600)
    published = False
    try:
        _os_compat.chmod_private(tmp_path, 0o600, is_dir=False)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        fd_to_close = fd
        fd = -1
        os.close(fd_to_close)
        for delay in (0.01, 0.03, 0.08):
            try:
                os.replace(str(tmp_path), str(path))
                published = True
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32):
                    raise
                time.sleep(delay)
        if not published:
            os.replace(str(tmp_path), str(path))
            published = True
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not published:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Pure State Operations: Cursors, Seen Events, Term Age, Watchlist, Pending Proposals
# ---------------------------------------------------------------------------

def advance_cursors(
    existing: Mapping[str, str],
    updates: Mapping[str, str],
) -> dict[str, str]:
    """Monotonically advance cursors using UTC comparison (max(old, new))."""
    merged = dict(existing)
    for key, new_iso in updates.items():
        new_dt = parse_iso_utc(new_iso)
        if new_dt is None:
            continue
        old_iso = merged.get(key)
        old_dt = parse_iso_utc(old_iso) if old_iso else None
        if old_dt is None or new_dt > old_dt:
            merged[key] = format_iso_utc(new_dt)
    return merged


def merge_and_prune_seen_events(
    existing: Mapping[str, Sequence[str]],
    new_by_day: Mapping[str, Sequence[str]],
    *,
    today_ymd: str,
) -> tuple[dict[str, list[str]], list[str]]:
    """Merge per-day 12-char event hashes with 45d TTL, 20,000 hard cap, and 3-day overlap protection."""
    today = datetime.date.fromisoformat(today_ymd)
    ttl_cutoff = (today - datetime.timedelta(days=SEEN_EVENTS_TTL_DAYS)).isoformat()
    protected_cutoff = (today - datetime.timedelta(days=SEEN_EVENTS_PROTECTED_RECENT_DAYS)).isoformat()
    warnings: list[str] = []

    by_day: dict[str, set[str]] = {}
    for src_map in (existing, new_by_day):
        for ymd, hashes in src_map.items():
            if not _is_valid_ymd(ymd) or ymd < ttl_cutoff:
                continue
            bucket = by_day.setdefault(ymd, set())
            for h in hashes:
                if isinstance(h, str) and 8 <= len(h) <= 16:
                    bucket.add(h)

    protected_total = sum(len(hs) for d, hs in by_day.items() if d >= protected_cutoff)
    if protected_total > SEEN_EVENTS_MAX_TOTAL:
        raise SeenEventsOverflowError(
            f"protected recent seen_events ({protected_total}) exceeds hard limit {SEEN_EVENTS_MAX_TOTAL}; "
            "refusing to commit batch that would lose 48h overlap deduplication"
        )

    total = sum(len(hs) for hs in by_day.values())
    if total > SEEN_EVENTS_MAX_TOTAL:
        # Evict oldest non-protected dates first
        evictable_days = sorted(d for d in by_day if d < protected_cutoff)
        for d in evictable_days:
            if total <= SEEN_EVENTS_MAX_TOTAL:
                break
            excess = total - SEEN_EVENTS_MAX_TOTAL
            if len(by_day[d]) <= excess:
                total -= len(by_day[d])
                del by_day[d]
            else:
                kept = sorted(by_day[d])[excess:]
                total -= excess
                by_day[d] = set(kept)
        warnings.append(
            f"seen_events trimmed oldest non-protected entries to stay within {SEEN_EVENTS_MAX_TOTAL} cap"
        )

    return {d: sorted(by_day[d]) for d in sorted(by_day) if by_day[d]}, warnings


def sync_term_first_known(
    existing: Mapping[str, str],
    personal_terms: Sequence[str],
    *,
    today_ymd: str,
) -> dict[str, str]:
    """Keep earliest known date for existing terms, stamp new terms today, drop removed terms."""
    out: dict[str, str] = {}
    for term in personal_terms:
        low = term.strip().lower()
        if not low:
            continue
        prev = existing.get(low)
        out[low] = prev if (prev and _is_valid_ymd(prev)) else today_ymd
    return out


def can_repropose_deferred(entry: Mapping[str, Any], *, today_ymd: str) -> bool:
    """Return True if an entry is NOT blocked by defer cooldown.

    A deferred item can re-enter proposals ONLY when BOTH:
      1. ``today_ymd > deferred_until`` (cooldown expired), AND
      2. There is at least one independent day in ``entry["days"]`` strictly after ``deferred_at``.
    """
    deferred_until = entry.get("deferred_until")
    deferred_at = entry.get("deferred_at")
    if not deferred_until:
        return True
    if today_ymd <= deferred_until:
        return False
    if not deferred_at:
        return True
    days = entry.get("days") or []
    return any(isinstance(d, str) and d > deferred_at for d in days)


def is_actively_deferred(entry: Mapping[str, Any], *, today_ymd: str) -> bool:
    deferred_until = entry.get("deferred_until")
    return bool(isinstance(deferred_until, str) and deferred_until >= today_ymd)


def upsert_watchlist_entry(
    watchlist: dict[str, dict[str, Any]],
    *,
    kind: str,
    canonical: str,
    wrong: str = "",
    days: Sequence[str] = (),
    hosts: Sequence[str] = (),
    sources: Sequence[str] = (),
    reason_codes: Sequence[str] = (),
    evidence_refs: Sequence[str] = (),
    revert_refs: Sequence[str] = (),
    deferred_at: str | None = None,
    deferred_until: str | None = None,
    today_ymd: str,
) -> str:
    """Idempotently merge observation evidence into ``watchlist`` using set unions (never raw +=1)."""
    wkey = make_watchlist_key(kind, canonical, wrong)
    prev = watchlist.get(wkey)
    valid_days = [d for d in days if _is_valid_ymd(d)]
    if prev is None:
        merged_days = sorted(set(valid_days or [today_ymd]))[-WATCHLIST_MAX_DAYS:]
        merged_hosts = sorted({normalize_host_label(h) for h in hosts if h})
        merged_sources = sorted({s.strip().lower() for s in sources if s})
        merged_reasons = [c for c in dict.fromkeys(reason_codes) if c in ALLOWED_REASON_CODES]
        merged_ev = list(dict.fromkeys(evidence_refs))[-WATCHLIST_MAX_EVIDENCE_REFS:]
        merged_rev = list(dict.fromkeys(revert_refs))[-WATCHLIST_MAX_REVERT_REFS:]
        first_seen = merged_days[0]
        last_seen = merged_days[-1]
        d_at = deferred_at
        d_until = deferred_until
    else:
        all_days = sorted(set(prev.get("days") or []) | set(valid_days))
        if not all_days:
            all_days = [prev.get("last_seen") or today_ymd]
        merged_days = all_days[-WATCHLIST_MAX_DAYS:]
        first_seen = min(prev.get("first_seen") or merged_days[0], merged_days[0])
        last_seen = max(prev.get("last_seen") or merged_days[-1], merged_days[-1])
        merged_hosts = sorted(set(prev.get("hosts") or []) | {normalize_host_label(h) for h in hosts if h})
        merged_sources = sorted(set(prev.get("sources") or []) | {s.strip().lower() for s in sources if s})
        merged_reasons = [
            c for c in dict.fromkeys([*(prev.get("reason_codes") or []), *reason_codes]) if c in ALLOWED_REASON_CODES
        ]
        merged_ev = list(dict.fromkeys([*(prev.get("evidence_refs") or []), *evidence_refs]))[-WATCHLIST_MAX_EVIDENCE_REFS:]
        merged_rev = list(dict.fromkeys([*(prev.get("revert_refs") or []), *revert_refs]))[-WATCHLIST_MAX_REVERT_REFS:]
        d_at = deferred_at if deferred_at is not None else prev.get("deferred_at")
        d_until = deferred_until if deferred_until is not None else prev.get("deferred_until")

    watchlist[wkey] = {
        "kind": kind,
        "canonical": canonical.strip(),
        "wrong": wrong.strip() if kind in ("alias", "remove_alias") else "",
        "first_seen": first_seen,
        "last_seen": last_seen,
        "days": merged_days,
        "hosts": merged_hosts,
        "sources": merged_sources,
        "reason_codes": merged_reasons,
        "evidence_refs": merged_ev,
        "revert_refs": merged_rev,
        "deferred_at": d_at,
        "deferred_until": d_until,
    }
    return wkey


def upsert_watchlist_from_record(
    watchlist: dict[str, dict[str, Any]],
    record: Mapping[str, Any],
    *,
    today_ymd: str,
    deferred_at: str | None = None,
    deferred_until: str | None = None,
) -> str:
    """Shared helper to upsert a proposal/watchlist record into ``watchlist`` without repeating field unpacking."""
    raw_kind = str(record.get("kind") or "").strip()
    if raw_kind in ALLOWED_WATCHLIST_KINDS:
        kind = raw_kind
    else:
        kind = watchlist_kind_for_op(str(record.get("op") or "add_term"))
    wrong = str(record.get("wrong") or "") if kind in ("alias", "remove_alias") else ""
    return upsert_watchlist_entry(
        watchlist,
        kind=kind,
        canonical=str(record.get("canonical") or ""),
        wrong=wrong,
        days=record.get("days") or (),
        hosts=record.get("hosts") or (),
        sources=record.get("sources") or (),
        reason_codes=record.get("reason_codes") or (),
        evidence_refs=record.get("evidence_refs") or (),
        revert_refs=record.get("revert_refs") or (),
        deferred_at=deferred_at,
        deferred_until=deferred_until,
        today_ymd=today_ymd,
    )


def _personal_alias_map(
    personal_table: HotwordsTable,
    raw_aliases_by_term: Mapping[str, Sequence[str]] | None = None,
) -> tuple[set[str], dict[str, set[str]], set[str]]:
    terms_low: set[str] = set()
    aliases_by_low: dict[str, set[str]] = {}
    pinned_low: set[str] = set()
    for e in personal_table.entries:
        low = e.term.lower()
        terms_low.add(low)
        if e.pinned:
            pinned_low.add(low)
        al_set = aliases_by_low.setdefault(low, set())
        for a in e.aliases:
            al_set.add(a.lower())
        if raw_aliases_by_term:
            for a in raw_aliases_by_term.get(low, ()):
                al_set.add(a.lower())
    return terms_low, aliases_by_low, pinned_low


def reconcile_and_prune_watchlist(
    watchlist: Mapping[str, Mapping[str, Any]],
    personal_table: HotwordsTable,
    suppress_table: SuppressTable | None,
    *,
    today_ymd: str,
    raw_aliases_by_term: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Reconcile watchlist against latest personal/suppress, decay stale weak entries, and cap at 400."""
    terms_low, aliases_by_low, pinned_low = _personal_alias_map(personal_table, raw_aliases_by_term)
    today = datetime.date.fromisoformat(today_ymd)
    decay_cutoff = (today - datetime.timedelta(days=WATCHLIST_DECAY_DAYS)).isoformat()

    kept: dict[str, dict[str, Any]] = {}
    for wkey, raw_entry in watchlist.items():
        entry = dict(raw_entry)
        kind = str(entry.get("kind") or "")
        canon = str(entry.get("canonical") or "").strip()
        wrong = str(entry.get("wrong") or "").strip()
        canon_low = canon.lower()
        wrong_low = wrong.lower()
        if not canon or kind not in ALLOWED_WATCHLIST_KINDS:
            continue

        # Reconcile against suppress.txt (only applies to additive term/alias recommendations)
        if suppress_table is not None:
            if kind == "term" and suppress_table.is_whole_suppressed(canon):
                continue
            if kind == "alias" and (
                suppress_table.is_whole_suppressed(canon)
                or suppress_table.is_alias_suppressed(canon, wrong)
            ):
                continue

        # Reconcile against personal.txt by op semantics (maintenance ops preserved while still actionable!)
        if kind == "term" and canon_low in terms_low:
            continue
        if kind == "alias" and canon_low in aliases_by_low and wrong_low in aliases_by_low[canon_low]:
            continue
        if kind == "pin" and (canon_low not in terms_low or canon_low in pinned_low):
            continue
        if kind == "unpin" and (canon_low not in terms_low or canon_low not in pinned_low):
            continue
        if kind == "remove_term" and canon_low not in terms_low:
            continue
        if kind == "remove_alias" and (canon_low not in aliases_by_low or wrong_low not in aliases_by_low[canon_low]):
            continue
        if kind == "reposition" and canon_low not in terms_low:
            continue

        days = sorted({d for d in (entry.get("days") or []) if _is_valid_ymd(d)})[-WATCHLIST_MAX_DAYS:]
        last_seen = str(entry.get("last_seen") or (days[-1] if days else today_ymd))
        reasons = [c for c in (entry.get("reason_codes") or []) if c in ALLOWED_REASON_CODES]
        active_defer = is_actively_deferred(entry, today_ymd=today_ymd)

        # 60-day decay for weak ordinary entries
        if (
            last_seen < decay_cutoff
            and len(days) < 3
            and not active_defer
            and "user_correction" not in reasons
        ):
            continue

        entry["days"] = days
        entry["reason_codes"] = reasons
        entry["evidence_refs"] = list(dict.fromkeys(entry.get("evidence_refs") or []))[-WATCHLIST_MAX_EVIDENCE_REFS:]
        entry["revert_refs"] = list(dict.fromkeys(entry.get("revert_refs") or []))[-WATCHLIST_MAX_REVERT_REFS:]
        kept[wkey] = entry

    if len(kept) <= WATCHLIST_MAX_ITEMS:
        return kept

    # Cap at 400: ALWAYS protect actively deferred items first, then strongest/newest evidence
    def _retention_priority(kv: tuple[str, dict[str, Any]]) -> tuple[int, int, int, int, str, str]:
        k, e = kv
        active_def = 1 if is_actively_deferred(e, today_ymd=today_ymd) else 0
        has_corr = 1 if "user_correction" in (e.get("reason_codes") or ()) else 0
        day_cnt = len(e.get("days") or ())
        ev_cnt = len(e.get("evidence_refs") or ())
        last_s = str(e.get("last_seen") or "")
        return (active_def, has_corr, day_cnt, ev_cnt, last_s, k)

    ranked = sorted(kept.items(), key=_retention_priority, reverse=True)
    return dict(ranked[:WATCHLIST_MAX_ITEMS])


def reconcile_proposal_item(
    item: Mapping[str, Any],
    personal_table: HotwordsTable,
    suppress_table: SuppressTable | None,
    *,
    raw_aliases_by_term: Mapping[str, Sequence[str]] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Reconcile a single proposal item against current ``personal.txt`` and ``suppress.txt``.

    Returns ``(item_copy, None)`` if still actionable, or ``(None, skip_reason)`` if already
    satisfied externally or blocked by ``suppress.txt``.
    """
    terms_low, aliases_by_low, pinned_low = _personal_alias_map(personal_table, raw_aliases_by_term)
    op = str(item.get("op") or "")
    canon = str(item.get("canonical") or "").strip()
    wrong = str(item.get("wrong") or "").strip()
    canon_low = canon.lower()
    wrong_low = wrong.lower()

    if op == "add_term":
        if suppress_table is not None and suppress_table.is_whole_suppressed(canon):
            return None, "suppressed"
        if canon_low in terms_low:
            if item.get("tier_hint") == "pinned" and canon_low not in pinned_low:
                # Term already added externally, but pin request remains actionable
                converted = dict(item)
                converted["op"] = "pin"
                converted["wrong"] = ""
                return converted, None
            return None, "already_in_personal"
    elif op == "add_alias":
        if suppress_table is not None and (
            suppress_table.is_whole_suppressed(canon)
            or suppress_table.is_alias_suppressed(canon, wrong)
        ):
            return None, "suppressed"
        if canon_low in aliases_by_low and wrong_low in aliases_by_low[canon_low]:
            return None, "already_in_personal"
    elif op == "remove_term":
        if canon_low not in terms_low:
            return None, "already_removed"
    elif op == "remove_alias":
        if canon_low not in aliases_by_low or wrong_low not in aliases_by_low[canon_low]:
            return None, "already_removed"
    elif op == "pin":
        if canon_low not in terms_low:
            return None, "term_missing"
        if canon_low in pinned_low:
            return None, "already_pinned"
    elif op == "unpin":
        if canon_low not in terms_low:
            return None, "term_missing"
        if canon_low not in pinned_low:
            return None, "already_unpinned"
    elif op == "reposition":
        if canon_low not in terms_low:
            return None, "term_missing"

    return dict(item), None


def _item_merge_key(item: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(item.get("op") or ""),
        str(item.get("canonical") or "").strip().lower(),
        str(item.get("wrong") or "").strip().lower(),
    )


def _mark_mutually_exclusive_conflicts(items: list[dict[str, Any]]) -> None:
    by_term_ops: dict[str, set[str]] = {}
    by_alias_ops: dict[tuple[str, str], set[str]] = {}
    for it in items:
        op = str(it.get("op") or "")
        c_low = str(it.get("canonical") or "").strip().lower()
        w_low = str(it.get("wrong") or "").strip().lower()
        by_term_ops.setdefault(c_low, set()).add(op)
        if w_low:
            by_alias_ops.setdefault((c_low, w_low), set()).add(op)

    for it in items:
        op = str(it.get("op") or "")
        c_low = str(it.get("canonical") or "").strip().lower()
        w_low = str(it.get("wrong") or "").strip().lower()
        term_ops = by_term_ops.get(c_low, set())
        alias_ops = by_alias_ops.get((c_low, w_low), set()) if w_low else set()
        conflict = False
        for a, b in _MUTUALLY_EXCLUSIVE_TERM_OPS:
            if op in (a, b) and a in term_ops and b in term_ops:
                conflict = True
        for a, b in _MUTUALLY_EXCLUSIVE_ALIAS_OPS:
            if op in (a, b) and a in alias_ops and b in alias_ops:
                conflict = True
        if conflict:
            it["conflict"] = True
        else:
            it.pop("conflict", None)


def _mint_proposal_id(now_dt: datetime.datetime) -> str:
    return f"{now_dt.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def _max_numeric_item_id(items: Sequence[Mapping[str, Any]]) -> int:
    max_n = 0
    for it in items:
        raw_id = str(it.get("id") or "")
        if raw_id.startswith("p") and raw_id[1:].isdigit():
            max_n = max(max_n, int(raw_id[1:]))
    return max_n


def _next_item_id(seq_box: list[int], used_ids: set[str]) -> str:
    """Monotonically mint the next ``pN`` ID (never backfilling/reusing deleted IDs within a proposal lifecycle)."""
    n = max(1, seq_box[0])
    while f"p{n}" in used_ids:
        n += 1
    pid = f"p{n}"
    used_ids.add(pid)
    seq_box[0] = n + 1
    return pid


def promote_eligible_watchlist_entries(
    watchlist: dict[str, dict[str, Any]],
    *,
    today_ymd: str,
) -> list[dict[str, Any]]:
    """Return watchlist entries that accumulated enough cross-night evidence to promote into pending_proposal.

    Rules:
    - Entries with ANY historical ``revert_refs`` are NEVER promoted.
    - Deferred entries must satisfy ``can_repropose_deferred`` (expired + new day > ``deferred_at``).
    - ``alias`` requires ``len(days) >= 2`` or ``user_correction`` (with zero ``revert_refs``).
    - ``term`` requires ``len(days) >= 2`` or ``user_correction`` or ``draft_final_diff`` (with zero ``revert_refs``).
    """
    promoted: list[dict[str, Any]] = []
    for entry in watchlist.values():
        kind = str(entry.get("kind") or "")
        if kind not in ("term", "alias"):
            continue
        if entry.get("revert_refs"):
            continue
        if not can_repropose_deferred(entry, today_ymd=today_ymd):
            continue
        days = entry.get("days") or []
        reasons = list(entry.get("reason_codes") or [])
        if kind == "alias":
            eligible = len(days) >= 2 or "user_correction" in reasons
        else:
            eligible = len(days) >= 2 or "user_correction" in reasons or "draft_final_diff" in reasons
        if not eligible:
            continue
        if len(days) >= 2 and "multi_day" not in reasons:
            reasons.append("multi_day")
        if len(entry.get("hosts") or []) >= 2 and "cross_host" not in reasons:
            reasons.append("cross_host")
        op = op_for_watchlist_kind(kind)
        promoted.append({
            "op": op,
            "canonical": entry["canonical"],
            "wrong": entry.get("wrong") or "",
            "tier_hint": "aliased" if op == "add_alias" else "plain",
            "reason_codes": reasons or (["draft_final_diff"] if op == "add_alias" else ["semantic_domain_term"]),
            "days": list(days),
            "hosts": list(entry.get("hosts") or []),
            "sources": list(entry.get("sources") or []),
            "evidence_refs": list(entry.get("evidence_refs") or []),
            "revert_refs": [],
            "independent_events": max(len(entry.get("evidence_refs") or []), len(days), 1),
        })
    return promoted


def merge_pending_proposals(
    existing_proposal: Mapping[str, Any] | None,
    new_items: Sequence[Mapping[str, Any]],
    *,
    window_info: Mapping[str, Any],
    personal_table: HotwordsTable,
    suppress_table: SuppressTable | None,
    watchlist: dict[str, dict[str, Any]],
    now_dt: datetime.datetime,
    today_ymd: str,
    raw_aliases_by_term: Mapping[str, Sequence[str]] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    """Merge multi-night proposals idempotently without losing IDs, conflicts, or overflow items.

    - Preserves original ``proposal_id``, ``created_at``, and monotonic ``next_item_seq`` across nights.
    - Reconciles against latest ``personal.txt`` and ``suppress.txt``.
    - Blocks entries whose historical ``watchlist`` record contains ``revert_refs`` (demoting back to watchlist).
    - Respects active defer cooldowns in ``watchlist`` for ALL op types (incl. maintenance ops).
    - Preserves mutually exclusive ops side-by-side with ``conflict=True`` (never last-night-wins).
    - Caps ``pending_proposal.items`` at 40; overflow items flow back into ``watchlist`` instead of being dropped.
    """
    now_iso = format_iso_utc(now_dt)
    merged_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    used_ids: set[str] = set()
    existing_keys: set[tuple[str, str, str]] = set()
    seq_start = 1

    if existing_proposal and isinstance(existing_proposal.get("items"), list):
        raw_existing_items = existing_proposal["items"]
        prev_seq = existing_proposal.get("next_item_seq")
        seq_start = max(
            int(prev_seq) if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) else 1,
            _max_numeric_item_id(raw_existing_items) + 1,
        )
        for raw_it in raw_existing_items:
            rec_it, _ = reconcile_proposal_item(
                raw_it, personal_table, suppress_table, raw_aliases_by_term=raw_aliases_by_term
            )
            if rec_it is None:
                continue
            # Also check if historical watchlist accumulated revert_refs for this item
            wkind_ex = watchlist_kind_for_op(str(rec_it.get("op") or ""))
            wkey_ex = make_watchlist_key(
                wkind_ex,
                str(rec_it.get("canonical") or ""),
                str(rec_it.get("wrong") or "") if wkind_ex in ("alias", "remove_alias") else "",
            )
            wl_ex = watchlist.get(wkey_ex)
            if (wl_ex and wl_ex.get("revert_refs")) or rec_it.get("revert_refs"):
                upsert_watchlist_from_record(watchlist, rec_it, today_ymd=today_ymd)
                continue
            mk = _item_merge_key(rec_it)
            used_ids.add(str(rec_it.get("id") or ""))
            merged_by_key[mk] = rec_it
            existing_keys.add(mk)

    seq_box = [seq_start]

    for raw_new in new_items:
        rec_new, _ = reconcile_proposal_item(
            raw_new, personal_table, suppress_table, raw_aliases_by_term=raw_aliases_by_term
        )
        if rec_new is None:
            continue
        op = str(rec_new.get("op") or "")
        canon = str(rec_new.get("canonical") or "").strip()
        wrong = str(rec_new.get("wrong") or "").strip()
        wkind = watchlist_kind_for_op(op)
        wkey = make_watchlist_key(wkind, canon, wrong if wkind in ("alias", "remove_alias") else "")

        # Respect defer cooldown & historical revert_refs in watchlist for ALL op types
        if wkey in watchlist:
            upsert_watchlist_from_record(watchlist, rec_new, today_ymd=today_ymd)
            wl_entry = watchlist[wkey]
            if wl_entry.get("revert_refs"):
                continue
            if not can_repropose_deferred(wl_entry, today_ymd=today_ymd):
                continue
        elif rec_new.get("revert_refs"):
            upsert_watchlist_from_record(watchlist, rec_new, today_ymd=today_ymd)
            continue

        mk = _item_merge_key(rec_new)
        if mk in merged_by_key:
            cur = merged_by_key[mk]
            days = sorted(set(cur.get("days") or []) | set(rec_new.get("days") or []))[-WATCHLIST_MAX_DAYS:]
            hosts = sorted(set(cur.get("hosts") or []) | set(rec_new.get("hosts") or []))
            sources = sorted(set(cur.get("sources") or []) | set(rec_new.get("sources") or []))
            reasons = [
                c
                for c in dict.fromkeys([*(cur.get("reason_codes") or []), *(rec_new.get("reason_codes") or [])])
                if c in ALLOWED_REASON_CODES
            ]
            ev_refs = list(
                dict.fromkeys([*(cur.get("evidence_refs") or []), *(rec_new.get("evidence_refs") or [])])
            )[-WATCHLIST_MAX_EVIDENCE_REFS:]
            rev_refs = list(
                dict.fromkeys([*(cur.get("revert_refs") or []), *(rec_new.get("revert_refs") or [])])
            )[-WATCHLIST_MAX_REVERT_REFS:]
            cur["days"] = days
            cur["hosts"] = hosts
            cur["sources"] = sources
            cur["reason_codes"] = reasons
            cur["evidence_refs"] = ev_refs
            cur["revert_refs"] = rev_refs
            cur["independent_events"] = max(
                int(cur.get("independent_events") or 0),
                int(rec_new.get("independent_events") or 0),
                len(ev_refs),
                len(days),
            )
            if rec_new.get("tier_hint") == "pinned":
                cur["tier_hint"] = "pinned"
        else:
            days = sorted({d for d in (rec_new.get("days") or []) if _is_valid_ymd(d)})[-WATCHLIST_MAX_DAYS:]
            ev_refs = list(dict.fromkeys(rec_new.get("evidence_refs") or []))[-WATCHLIST_MAX_EVIDENCE_REFS:]
            rev_refs = list(dict.fromkeys(rec_new.get("revert_refs") or []))[-WATCHLIST_MAX_REVERT_REFS:]
            reasons = [c for c in dict.fromkeys(rec_new.get("reason_codes") or []) if c in ALLOWED_REASON_CODES]
            merged_by_key[mk] = {
                "id": _next_item_id(seq_box, used_ids),
                "op": op,
                "canonical": canon,
                "wrong": wrong if op in ("add_alias", "remove_alias") else "",
                "tier_hint": rec_new.get("tier_hint") or ("aliased" if op == "add_alias" else "plain"),
                "reason_codes": reasons,
                "days": days,
                "hosts": sorted({normalize_host_label(h) for h in (rec_new.get("hosts") or []) if h}),
                "sources": sorted({str(s).strip().lower() for s in (rec_new.get("sources") or []) if s}),
                "evidence_refs": ev_refs,
                "revert_refs": rev_refs,
                "independent_events": max(int(rec_new.get("independent_events") or 0), len(ev_refs), len(days), 1),
                "first_proposed_at": rec_new.get("first_proposed_at") or now_iso,
            }

    all_items = list(merged_by_key.values())
    _mark_mutually_exclusive_conflicts(all_items)

    # Cap at 40 items: keep existing / conflicting / strong-evidence items; demote overflow to watchlist
    if len(all_items) > PENDING_PROPOSAL_MAX_ITEMS:
        def _prop_rank(it: dict[str, Any]) -> tuple[int, int, int, int, int, str]:
            mk = _item_merge_key(it)
            is_existing = 1 if mk in existing_keys else 0
            is_conflict = 1 if it.get("conflict") else 0
            has_corr = 1 if "user_correction" in (it.get("reason_codes") or ()) else 0
            days_n = len(it.get("days") or ())
            ev_n = int(it.get("independent_events") or 0)
            return (is_conflict, is_existing, has_corr, days_n, ev_n, str(it.get("id") or ""))

        ranked = sorted(all_items, key=_prop_rank, reverse=True)
        kept_items = ranked[:PENDING_PROPOSAL_MAX_ITEMS]
        overflow_items = ranked[PENDING_PROPOSAL_MAX_ITEMS:]
        for ov in overflow_items:
            upsert_watchlist_from_record(watchlist, ov, today_ymd=today_ymd)
        all_items = kept_items
        _mark_mutually_exclusive_conflicts(all_items)

    if not all_items:
        return None, watchlist

    # Stable display order by numeric item ID
    def _id_sort_key(it: dict[str, Any]) -> tuple[int, str]:
        raw_id = str(it.get("id") or "")
        if raw_id.startswith("p") and raw_id[1:].isdigit():
            return (int(raw_id[1:]), raw_id)
        return (10**9, raw_id)

    all_items.sort(key=_id_sort_key)

    old_win = (existing_proposal.get("window") or {}) if existing_proposal else {}
    from_candidates = [x for x in (old_win.get("from_ts"), window_info.get("from_ts")) if isinstance(x, str) and parse_iso_utc(x)]
    to_candidates = [x for x in (old_win.get("to_ts"), window_info.get("to_ts")) if isinstance(x, str) and parse_iso_utc(x)]
    merged_from = min(from_candidates, key=lambda s: parse_iso_utc(s) or now_dt) if from_candidates else now_iso
    merged_to = max(to_candidates, key=lambda s: parse_iso_utc(s) or now_dt) if to_candidates else now_iso
    merged_hosts = sorted(set(old_win.get("hosts") or []) | set(window_info.get("hosts") or []))
    merged_covered = sorted(set(old_win.get("sources_covered") or []) | set(window_info.get("sources_covered") or []))
    merged_incomplete = sorted(
        (set(old_win.get("sources_incomplete") or []) | set(window_info.get("sources_incomplete") or []))
        - set(window_info.get("sources_covered") or [])
    )

    proposal = {
        "proposal_id": (
            str(existing_proposal["proposal_id"])
            if existing_proposal and existing_proposal.get("proposal_id")
            else _mint_proposal_id(now_dt)
        ),
        "created_at": (
            str(existing_proposal["created_at"])
            if existing_proposal and existing_proposal.get("created_at")
            else now_iso
        ),
        "updated_at": now_iso,
        "next_item_seq": max(seq_box[0], _max_numeric_item_id(all_items) + 1),
        "window": {
            "from_ts": merged_from,
            "to_ts": merged_to,
            "hosts": merged_hosts,
            "sources_covered": merged_covered,
            "sources_incomplete": merged_incomplete,
        },
        "items": all_items,
    }
    return proposal, watchlist
