"""Pure in-memory personal recent dictation history core for ``general`` mode (Stage 2 only).

Zero disk I/O, zero network I/O, and thread-safe (optional persistence lives in
``general_history_store.py``). Entries are normalized individually on ``append`` and
concatenated with ``"\\n\\n"`` inside forward-anchored sealed chunks (default 10K chars/chunk,
40K chars/bucket) with whole-chunk eviction so sealed prefix blocks stay byte-identical
across turns and daemon restarts.
"""
from __future__ import annotations

from collections import OrderedDict, deque
import datetime
import hashlib
import re
import threading
import time
from typing import Any, Callable, Mapping
import urllib.parse

from .config import (
    DEFAULT_GENERAL_HISTORY_CHUNK_CHARS,
    DEFAULT_GENERAL_HISTORY_MAX_CHARS,
    GeneralHistoryConfig,
)
from .llm_common import normalize_reference_block_body

GENERAL_HISTORY_APP_KEY_PREFIX = "avi-general:app:"
DEFAULT_GENERAL_HISTORY_TOTAL_MAX_CHARS: int = 200_000
DEFAULT_GENERAL_HISTORY_MAX_BUCKETS: int = 32
_APP_DISPLAY_MAX_CHARS: int = 24
_APP_BUCKET_MAX_CHARS: int = 128
_APP_BUCKET_PREFIXES: tuple[str, ...] = ("bp:", "bid:", "proc:")
_MAX_EVICTION_EPOCH: int = (1 << 63) - 1
_ENTRY_SEP: str = "\n\n"

_SANITIZE_APP_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\[\]<>]+")
_WS_RUN_RE = re.compile(r"\s+")


def _sanitize_single_line(raw: str) -> str:
    if not raw:
        return ""
    cleaned = _SANITIZE_APP_RE.sub(" ", str(raw))
    return _WS_RUN_RE.sub(" ", cleaned).strip()


def _encode_app_bucket_token(source: str, *raw_parts: str) -> str:
    # Percent-encoding is injective on all Unicode strings and always encodes ":" as "%3A"
    # and "#" as "%23", so multi-part keys and overlong "#<16hex>" suffixes stay collision-free.
    encoded = ":".join((source, *(urllib.parse.quote(part, safe=".-_") for part in raw_parts)))
    if len(encoded) <= _APP_BUCKET_MAX_CHARS:
        return encoded
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
    prefix_cap = _APP_BUCKET_MAX_CHARS - len(digest) - 1
    return f"{encoded[:prefix_cap]}#{digest}"


def normalize_app_bucket_id(process: str = "", bundle_id: str = "") -> str:
    """Derive a collision-free per-app bucket ID from ``bundle_id`` and/or ``process`` (never window title)."""
    bid = (bundle_id or "").strip().lower()
    proc = (process or "").strip().lower()
    if bid and proc:
        return _encode_app_bucket_token("bp", bid, proc)
    if bid:
        return _encode_app_bucket_token("bid", bid)
    if proc:
        return _encode_app_bucket_token("proc", proc)
    return ""


def format_app_display_name(process: str = "", bundle_id: str = "") -> str:
    """Format a compact display app name (<=24 chars) from ``process`` or ``bundle_id`` (never window title)."""
    proc = _sanitize_single_line(process)
    if proc:
        low = proc.lower()
        for suf in (".exe", ".app"):
            if low.endswith(suf) and len(proc) > len(suf):
                proc = proc[: -len(suf)].strip()
                break
        return proc[:_APP_DISPLAY_MAX_CHARS]
    bid = _sanitize_single_line(bundle_id)
    if bid:
        tail = bid.rsplit(".", 1)[-1].strip()
        if tail:
            return tail[:_APP_DISPLAY_MAX_CHARS]
    return ""


def _resolve_bucket_id(scope: str, *, process: str = "", bundle_id: str = "") -> str:
    if scope == "global":
        return "global"
    if scope == "app":
        return normalize_app_bucket_id(process=process, bundle_id=bundle_id)
    return ""


def _is_valid_utf8_str(value: Any) -> bool:
    """Return True only when ``value`` is a ``str`` with no lone UTF-16 surrogates."""
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _ts_to_local_dt(ts: float, tz: datetime.tzinfo | None = None) -> datetime.datetime:
    utc_dt = datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc)
    return utc_dt.astimezone(tz) if tz is not None else utc_dt.astimezone()


class _HistoryBucket:
    __slots__ = ("sealed_chunks", "sealed_chars", "active_entries", "active_chars", "eviction_epoch")

    def __init__(self) -> None:
        self.sealed_chunks: deque[str] = deque()
        self.sealed_chars: int = 0
        self.active_entries: list[str] = []
        self.active_chars: int = 0
        self.eviction_epoch: int = 0

    @property
    def total_chars(self) -> int:
        return self.sealed_chars + self.active_chars

    def render_chunks(self) -> tuple[str, ...]:
        if not self.active_entries:
            return tuple(self.sealed_chunks)
        return (*self.sealed_chunks, _ENTRY_SEP.join(self.active_entries))


class GeneralHistoryStore:
    """Thread-safe pure in-memory store for ``general`` mode recent dictated final texts."""

    def __init__(
        self,
        cfg: GeneralHistoryConfig | None = None,
        *,
        total_max_chars: int | None = None,
        max_buckets: int = DEFAULT_GENERAL_HISTORY_MAX_BUCKETS,
        tz: datetime.tzinfo | None = None,
    ) -> None:
        eff_cfg = cfg if cfg is not None else GeneralHistoryConfig()
        self._enabled: bool = bool(eff_cfg.enabled)
        self._scope: str = (eff_cfg.scope or "global").strip().lower()
        self._max_chars: int = max(1, int(eff_cfg.max_chars or DEFAULT_GENERAL_HISTORY_MAX_CHARS))
        raw_chunk = int(eff_cfg.chunk_chars or DEFAULT_GENERAL_HISTORY_CHUNK_CHARS)
        self._chunk_chars: int = max(1, min(raw_chunk, self._max_chars))
        default_total_cap = max(DEFAULT_GENERAL_HISTORY_TOTAL_MAX_CHARS, self._max_chars * 4)
        self._total_max_chars: int = (
            max(self._max_chars, int(total_max_chars))
            if total_max_chars is not None
            else default_total_cap
        )
        self._max_buckets: int = max(1, int(max_buckets))
        self._tz: datetime.tzinfo | None = tz
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, _HistoryBucket] = OrderedDict()
        self._frozen: bool = False
        self._revision: int = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def max_chars(self) -> int:
        return self._max_chars

    @property
    def chunk_chars(self) -> int:
        return self._chunk_chars

    @property
    def frozen(self) -> bool:
        with self._lock:
            return self._frozen

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def freeze(self) -> None:
        """Prevent further in-memory appends or imports (used on close or account switch)."""
        with self._lock:
            self._frozen = True

    def clear(self) -> None:
        """Remove all in-memory buckets."""
        with self._lock:
            if self._buckets:
                self._buckets.clear()
                self._revision += 1

    def is_empty(self) -> bool:
        """Return True when no buckets hold any entries."""
        with self._lock:
            return not self._buckets

    def export_state(self) -> dict[str, Any]:
        """Export an ordered pure-data snapshot of all non-empty buckets (oldest -> newest)."""
        with self._lock:
            buckets_out: list[dict[str, Any]] = []
            for key, bucket in self._buckets.items():
                if not bucket.sealed_chunks and not bucket.active_entries:
                    continue
                buckets_out.append(
                    {
                        "key": key,
                        "eviction_epoch": bucket.eviction_epoch,
                        "sealed_chunks": list(bucket.sealed_chunks),
                        "active_entries": list(bucket.active_entries),
                    }
                )
            return {
                "scope": self._scope,
                "buckets": buckets_out,
            }

    def import_state(
        self,
        data: Mapping[str, Any],
        *,
        redact_fn: Callable[[str], str] | None = None,
    ) -> bool:
        """Restore pure-data buckets (preserving sealed chunk bytes), sanitize, and trim to current config.

        When ``redact_fn`` is provided, raw untrimmed ``sealed_chunks`` and ``active_entries`` are
        checked FIRST and any item hitting ``redact_fn`` is dropped whole before ``max_chars``
        trimming (preventing truncation from stripping prefixes like ``Bearer ``).

        Returns ``True`` if ``data`` was valid and applied, or ``False`` without modifying
        in-memory state when disabled, frozen, scope-mismatched, unencodable (lone surrogates),
        or structurally invalid.
        """
        if not self._enabled or not isinstance(data, Mapping):
            return False
        raw_scope = data.get("scope")
        if not isinstance(raw_scope, str) or raw_scope != self._scope:
            return False
        raw_buckets = data.get("buckets")
        if not isinstance(raw_buckets, list):
            return False
        if self._scope == "global" and len(raw_buckets) > 1:
            return False

        restored: OrderedDict[str, _HistoryBucket] = OrderedDict()
        seen_keys: set[str] = set()
        for item in raw_buckets:
            if not isinstance(item, Mapping):
                return False
            key = item.get("key")
            if not _is_valid_utf8_str(key) or not key or key in seen_keys:
                return False
            if self._scope == "global":
                if key != "global":
                    return False
            elif self._scope == "app":
                if len(key) > _APP_BUCKET_MAX_CHARS or not key.startswith(_APP_BUCKET_PREFIXES):
                    return False
            else:
                return False
            seen_keys.add(key)

            raw_epoch = item.get("eviction_epoch", 0)
            if (
                isinstance(raw_epoch, bool)
                or not isinstance(raw_epoch, int)
                or not (0 <= raw_epoch <= _MAX_EVICTION_EPOCH)
            ):
                return False

            raw_sealed = item.get("sealed_chunks")
            raw_active = item.get("active_entries")
            if not isinstance(raw_sealed, list) or not isinstance(raw_active, list):
                return False
            if any(not _is_valid_utf8_str(c) or not c for c in raw_sealed):
                return False
            if any(not _is_valid_utf8_str(e) or not e for e in raw_active):
                return False

            if redact_fn is not None:
                clean_sealed: list[str] = []
                dropped_sealed = 0
                for c in raw_sealed:
                    if redact_fn(c) != c:
                        dropped_sealed += 1
                        continue
                    clean_sealed.append(c)
                clean_active = [e for e in raw_active if redact_fn(e) == e]
            else:
                clean_sealed = list(raw_sealed)
                dropped_sealed = 0
                clean_active = list(raw_active)

            bucket = _HistoryBucket()
            bucket.eviction_epoch = min(_MAX_EVICTION_EPOCH, raw_epoch + dropped_sealed)
            bucket.sealed_chunks = deque(clean_sealed)
            bucket.sealed_chars = sum(len(c) for c in clean_sealed)
            bucket.active_entries = clean_active
            bucket.active_chars = (
                sum(len(e) for e in clean_active) + len(_ENTRY_SEP) * (len(clean_active) - 1)
                if clean_active
                else 0
            )

            while bucket.sealed_chunks and bucket.total_chars > self._max_chars:
                evicted = bucket.sealed_chunks.popleft()
                bucket.sealed_chars -= len(evicted)
                if bucket.eviction_epoch < _MAX_EVICTION_EPOCH:
                    bucket.eviction_epoch += 1

            if len(bucket.active_entries) > 1 and bucket.active_chars > self._max_chars:
                sep_len = len(_ENTRY_SEP)
                drop_idx = 0
                n_active = len(bucket.active_entries)
                while drop_idx < n_active - 1 and bucket.active_chars > self._max_chars:
                    bucket.active_chars -= len(bucket.active_entries[drop_idx]) + sep_len
                    drop_idx += 1
                if drop_idx > 0:
                    bucket.active_entries = bucket.active_entries[drop_idx:]

            if len(bucket.active_entries) == 1 and bucket.active_chars > self._max_chars:
                trimmed = bucket.active_entries[0][-self._max_chars :]
                if redact_fn is not None and redact_fn(trimmed) != trimmed:
                    bucket.active_entries.clear()
                    bucket.active_chars = 0
                else:
                    bucket.active_entries[0] = trimmed
                    bucket.active_chars = len(trimmed)

            if not bucket.sealed_chunks and not bucket.active_entries:
                continue
            restored[key] = bucket

        with self._lock:
            if self._frozen:
                return False
            self._buckets = restored
            if self._scope == "app" and self._buckets:
                newest_key = next(reversed(self._buckets))
                self._evict_lru_buckets_locked(keep_bucket_id=newest_key)
            self._revision += 1
        return True

    def resolve_cache_key(self, *, process: str = "", bundle_id: str = "") -> str:
        """Return per-app cache key for ``scope="app"`` or ``""`` for ``scope="global"``/disabled."""
        if not self._enabled or self._scope != "app":
            return ""
        bid = normalize_app_bucket_id(process=process, bundle_id=bundle_id)
        return f"{GENERAL_HISTORY_APP_KEY_PREFIX}{bid}" if bid else ""

    def append(
        self,
        text: str,
        *,
        process: str = "",
        bundle_id: str = "",
        ts: float | None = None,
        redact_fn: Callable[[str], str] | None = None,
    ) -> bool:
        """Append one confirmed, pasted ``general`` final transcript to memory; return True if stored."""
        if not self._enabled:
            return False
        bucket_id = _resolve_bucket_id(self._scope, process=process, bundle_id=bundle_id)
        if not bucket_id:
            return False
        raw_norm = (text or "").replace("\r\n", "\n").replace("\r", "\n")
        # Normalize each entry individually on append (never globally on render) so later
        # lenticular brackets cannot alter earlier entries and break prefix monotonicity.
        clean_text = normalize_reference_block_body(raw_norm)
        if not clean_text:
            return False

        eff_ts = time.time() if ts is None else float(ts)
        ts_str = _ts_to_local_dt(eff_ts, tz=self._tz).strftime("%m-%d %H:%M")
        app_disp = format_app_display_name(process=process, bundle_id=bundle_id)
        entry_prefix = f"[{ts_str} {app_disp}] " if app_disp else f"[{ts_str}] "
        max_body = max(1, self._chunk_chars - len(entry_prefix))
        body_text = clean_text[-max_body:] if len(clean_text) > max_body else clean_text
        entry_line = f"{entry_prefix}{body_text}"
        if redact_fn is not None and (
            redact_fn(text) != text or redact_fn(entry_line) != entry_line
        ):
            return False

        with self._lock:
            if self._frozen:
                return False
            bucket = self._buckets.get(bucket_id)
            if bucket is None:
                bucket = _HistoryBucket()
                self._buckets[bucket_id] = bucket
            else:
                self._buckets.move_to_end(bucket_id)

            if bucket.active_entries:
                add_len = len(_ENTRY_SEP) + len(entry_line)
                if bucket.active_chars + add_len > self._chunk_chars:
                    sealed_str = _ENTRY_SEP.join(bucket.active_entries)
                    bucket.sealed_chunks.append(sealed_str)
                    bucket.sealed_chars += len(sealed_str)
                    bucket.active_entries = [entry_line]
                    bucket.active_chars = len(entry_line)
                else:
                    bucket.active_entries.append(entry_line)
                    bucket.active_chars += add_len
            else:
                bucket.active_entries = [entry_line]
                bucket.active_chars = len(entry_line)

            while bucket.sealed_chunks and bucket.total_chars > self._max_chars:
                evicted = bucket.sealed_chunks.popleft()
                bucket.sealed_chars -= len(evicted)
                bucket.eviction_epoch += 1

            if self._scope == "app":
                self._evict_lru_buckets_locked(keep_bucket_id=bucket_id)
            self._revision += 1

        return True

    def _evict_lru_buckets_locked(self, *, keep_bucket_id: str) -> None:
        total_chars = sum(b.total_chars for b in self._buckets.values())
        if len(self._buckets) <= self._max_buckets and total_chars <= self._total_max_chars:
            return
        for cand_id in list(self._buckets.keys()):
            if cand_id == keep_bucket_id:
                continue
            if len(self._buckets) <= self._max_buckets and total_chars <= self._total_max_chars:
                break
            removed = self._buckets.pop(cand_id)
            total_chars -= removed.total_chars

    def snapshot_with_epoch(
        self, *, process: str = "", bundle_id: str = ""
    ) -> tuple[tuple[str, ...], int]:
        """Return ``(chunks, eviction_epoch)`` atomically for Stage 2, or ``((), 0)`` when empty/skipped."""
        if not self._enabled:
            return (), 0
        bucket_id = _resolve_bucket_id(self._scope, process=process, bundle_id=bundle_id)
        if not bucket_id:
            return (), 0
        with self._lock:
            bucket = self._buckets.get(bucket_id)
            if bucket is None:
                return (), 0
            return bucket.render_chunks(), bucket.eviction_epoch

    def snapshot(self, *, process: str = "", bundle_id: str = "") -> tuple[str, ...]:
        """Return immutable raw chunks (oldest -> newest) for Stage 2, or ``()`` when empty/skipped."""
        return self.snapshot_with_epoch(process=process, bundle_id=bundle_id)[0]
