"""Directory-locked atomic editor and CAS replacement primitives for personal/suppress hotwords files."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat
from typing import Iterator, Mapping, Sequence

from . import _os_compat
from ._vendor.py_zerokit import atomic_io as _zerokit_atomic_io
from ._vendor.py_zerokit.file_lock import LockBusyError
from .config import ConfigError, ensure_secure_dir, get_runtime_dir, resolve_app_home_dir
from .hotwords import (
    HOTWORDS_MAX_BYTES,
    HOTWORDS_MAX_ENTRIES,
    HotwordEntry,
    HotwordsTable,
    MAX_HOTWORD_ALIASES,
    _ALIAS_SEPARATOR,
    _ALIAS_SPLIT_RE,
    _BadHotwordsEncodingError,
    _INLINE_COMMENT_RE,
    _UNICODE_LINE_SEPS,
    _decode_hotwords_bytes,
    _ensure_hotwords_parent_dirs,
    _has_forbidden_line_chars,
    _hotwords_cache_key,
    _invalidate_hotwords_cache_entry,
    _parse_entry_cleaned_line,
    _parse_hotwords_core,
    _parse_section_header,
    _read_bounded_fd,
    _split_physical_lines,
    _strip_line_comment,
    dedupe_hotwords_ci,
    normalize_hotword_key,
    validate_hotword_aliases,
    validate_hotword_term,
)

class HotwordsConcurrentEditError(ConfigError):
    """Raised when a hotwords file changed on disk since the caller's last read."""


@dataclass(frozen=True)
class HotwordsEditResult:
    path: Path
    added: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    not_found: tuple[str, ...] = ()
    changed: bool = False
    updated: tuple[str, ...] = ()
    aliases_added: tuple[str, ...] = ()
    pinned: tuple[str, ...] = ()
    unpinned: tuple[str, ...] = ()
    aliases_removed: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    scope: str = "personal"


def _inspect_writable_target(target: Path) -> os.stat_result | None:
    """Ensure ``target`` is absent or a regular non-symlink file."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot inspect hotwords file {target}: {exc}") from None
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(
            f"refusing to write hotwords through symlink {target}; symlink the hotwords/ directory instead"
        )
    if stat.S_ISDIR(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"unsafe hotwords target (not a regular file): {target}")
    return st


def _resolve_hotwords_sidecar_lock_path(
    real_parent: str,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Return a managed runtime sidecar lock path for external directories (Windows only at lock time).

    When ``real_parent`` is inside the managed ``app_home``, returns ``None`` so Windows uses
    the in-directory ``.dir.lock``. For external directories (such as a git repo), hashes the
    normalized path into ``<runtime_dir>/locks/hotwords-<sha256[:16]>.lock`` so Windows never
    drops lock files inside user repositories. Raises ``ConfigError`` when no managed runtime
    directory can be resolved for an external directory (never silently falls back to creating
    ``.dir.lock`` in the external directory).
    """
    try:
        app_home = resolve_app_home_dir(env)
    except ConfigError:
        app_home = None
    norm_parent = os.path.normcase(real_parent)
    if app_home is not None:
        norm_home = os.path.normcase(os.path.realpath(str(app_home)))
        try:
            if os.path.commonpath([norm_parent, norm_home]) == norm_home:
                return None
        except ValueError:
            pass
    if env is not None and env is not os.environ:
        has_rt_hint = any(
            (env.get(k) or "").strip()
            for k in (
                "AGENT_VOICE_INPUT_RUNTIME_DIR",
                "XDG_RUNTIME_DIR",
                "XDG_CACHE_HOME",
                "HOME",
                "USERPROFILE",
                "LOCALAPPDATA",
            )
        )
        if not has_rt_hint:
            raise ConfigError(
                f"cannot resolve managed runtime directory for external hotwords lock ({real_parent})"
            )
    try:
        rt_dir = get_runtime_dir(env, create=False)
    except ConfigError as exc:
        raise ConfigError(
            f"cannot resolve managed runtime directory for external hotwords lock ({real_parent}): {exc}"
        ) from None
    if not str(rt_dir).strip():
        raise ConfigError(
            f"cannot resolve managed runtime directory for external hotwords lock ({real_parent})"
        )
    digest = hashlib.sha256(os.fsencode(norm_parent)).hexdigest()[:16]
    return rt_dir / "locks" / f"hotwords-{digest}.lock"


@contextmanager
def hotwords_edit_lock(
    target: Path,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> Iterator[None]:
    """Serialize read-modify-write edits via cross-platform directory mutex on resolved parent dir."""
    _ensure_hotwords_parent_dirs(target, env=env, create=True)
    real_parent = os.path.realpath(str(target.parent))
    def _prepare_sidecar() -> Path | None:
        sidecar = _resolve_hotwords_sidecar_lock_path(real_parent, env=env)
        if sidecar is not None:
            ensure_secure_dir(sidecar.parent.parent)
        return sidecar

    with _os_compat.acquire_dir_lock(
        real_parent,
        blocking=True,
        timeout=timeout,
        sidecar_lock_path=_prepare_sidecar,
        open_error_factory=lambda exc: ConfigError(
            f"cannot open hotwords directory for locking {real_parent}: {exc}"
        ),
    ):
        yield


_hotwords_edit_lock = hotwords_edit_lock


def _detect_eol(raw_lines: Sequence[str]) -> str:
    crlf = sum(1 for ln in raw_lines if ln.endswith("\r\n"))
    lf = sum(1 for ln in raw_lines if ln.endswith("\n") and not ln.endswith("\r\n"))
    return "\r\n" if crlf > lf else "\n"


def _read_full_for_edit(
    target: Path,
) -> tuple[str, bool, str, HotwordsTable, dict[str, tuple[str, ...]]]:
    """Read and validate the full ``target`` under edit lock; refuse oversized, non-UTF-8, or conflicted files."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    binary = getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(target), os.O_RDONLY | nofollow | binary)
    except OSError as exc:
        raise ConfigError(f"cannot open hotwords file {target} for editing: {exc}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):  # pragma: no cover - pre-checked by _inspect_writable_target
            raise ConfigError(f"unsafe hotwords target (not a regular file): {target}")
        raw_bytes = _read_bounded_fd(fd, HOTWORDS_MAX_BYTES + 1)
    finally:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - defensive close cleanup
            pass

    if len(raw_bytes) > HOTWORDS_MAX_BYTES:
        raise ConfigError(
            f"hotwords file {target} exceeds the {HOTWORDS_MAX_BYTES // 1024} KiB edit limit; "
            "trim the file manually before using CLI edits"
        )
    try:
        text, has_bom = _decode_hotwords_bytes(target, raw_bytes)
    except _BadHotwordsEncodingError as exc:
        raise ConfigError(str(exc)) from None

    raw_lines = _split_physical_lines(text, keepends=True)
    eol = _detect_eol(raw_lines)
    table, raw_alias_owners = _parse_hotwords_core(text, path=target, exists=True)
    if table.conflict_lines:
        raise ConfigError(
            f"hotwords file {target} contains unresolved git conflict block at line "
            f"{table.conflict_lines[0]}; resolve conflicts manually before editing"
        )
    if table.entry_limit_exceeded:
        raise ConfigError(
            f"hotwords file {target} exceeds the {HOTWORDS_MAX_ENTRIES} entry edit limit "
            f"({table.total_valid_entries} entries); trim the file manually before editing"
        )
    return text, has_bom, eol, table, raw_alias_owners


def _atomic_write_bytes_0600(
    target: Path,
    payload: bytes,
    *,
    env: Mapping[str, str] | None = None,
    max_bytes: int = HOTWORDS_MAX_BYTES,
) -> None:
    """Atomically write raw ``payload`` bytes to ``target`` with pre-write private permissions (``0600`` / NTFS DACL)."""
    if len(payload) > max_bytes:
        raise ConfigError(
            f"edited hotwords file {target} would exceed the {max_bytes // 1024} KiB limit "
            f"({len(payload)} bytes)"
        )
    _inspect_writable_target(target)
    _ensure_hotwords_parent_dirs(target, env=env, create=True)

    cache_key = _hotwords_cache_key(target)
    try:
        _os_compat.atomic_write_private_bytes(target, payload, mode=0o600)
    except _zerokit_atomic_io.DirectorySyncError:
        # os.replace() already succeeded and new content is visible on disk: evict stale cache first.
        _invalidate_hotwords_cache_entry(cache_key)
        raise
    _invalidate_hotwords_cache_entry(cache_key)


def replace_hotwords_file_if_unchanged(
    target: str | Path,
    expected_old: bytes | None,
    new_text: str,
    *,
    env: Mapping[str, str] | None = None,
    max_bytes: int = HOTWORDS_MAX_BYTES,
    already_locked: bool = False,
) -> bool:
    """Atomically replace ``target`` (``personal.txt`` or ``suppress.txt``) only if disk bytes match ``expected_old``.

    Pass ``expected_old=None`` when expecting the target file not to exist yet.
    Raises ``HotwordsConcurrentEditError`` if the file changed on disk since the caller's read.
    Returns ``True`` if written, or ``False`` when existing disk bytes already equal ``new_text``.
    """
    target_path = Path(target)
    payload = new_text.encode("utf-8")
    if len(payload) > max_bytes:
        raise ConfigError(
            f"edited hotwords file {target_path} would exceed the {max_bytes // 1024} KiB limit "
            f"({len(payload)} bytes)"
        )

    lock_ctx = nullcontext() if already_locked else hotwords_edit_lock(target_path, env=env)
    with lock_ctx:
        st = _inspect_writable_target(target_path)
        if st is None:
            current_bytes: bytes | None = None
        else:
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            binary = getattr(os, "O_BINARY", 0)
            try:
                fd = os.open(str(target_path), os.O_RDONLY | nofollow | binary)
            except OSError as exc:
                raise ConfigError(f"cannot open hotwords file {target_path} for verification: {exc}") from None
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):  # pragma: no cover - pre-checked by _inspect_writable_target
                    raise ConfigError(f"unsafe hotwords target (not a regular file): {target_path}")
                current_bytes = _read_bounded_fd(fd, max_bytes + 1)
            finally:
                try:
                    os.close(fd)
                except OSError:  # pragma: no cover - defensive close cleanup
                    pass
            if len(current_bytes) > max_bytes:
                raise ConfigError(
                    f"hotwords file {target_path} exceeds the {max_bytes // 1024} KiB edit limit; "
                    "trim the file manually before replacing"
                )

        if current_bytes != expected_old:
            raise HotwordsConcurrentEditError(
                f"hotwords file {target_path} changed on disk since last read; re-read and retry"
            )
        if current_bytes == payload:
            return False
        _atomic_write_bytes_0600(target_path, payload, env=env, max_bytes=max_bytes)
        return True


def _split_line_body_and_eol(raw_line: str) -> tuple[str, str]:
    if raw_line.endswith("\r\n"):
        return raw_line[:-2], "\r\n"
    if raw_line.endswith("\n"):
        return raw_line[:-1], "\n"
    return raw_line, ""


def _rewrite_raw_line_with_entry(raw_line: str, entry: HotwordEntry) -> str:
    """Replace the entry portion of ``raw_line`` while preserving leading whitespace, inline comment, and EOL."""
    body, line_eol = _split_line_body_and_eol(raw_line)
    leading_len = len(body) - len(body.lstrip(" "))
    leading_ws = body[:leading_len]
    content = body[leading_len:]
    m = _INLINE_COMMENT_RE.search(content)
    comment_suffix = content[m.start() :] if m is not None else ""
    return f"{leading_ws}{entry.format_line()}{comment_suffix}{line_eol}"


def _pin_raw_line_in_place(raw_line: str) -> str:
    """Add a leading ``!`` pin prefix while preserving the rest of the raw line verbatim."""
    body, line_eol = _split_line_body_and_eol(raw_line)
    leading_len = len(body) - len(body.lstrip(" "))
    leading_ws = body[:leading_len]
    content = body[leading_len:]
    if content.startswith("!"):
        return raw_line
    return f"{leading_ws}!{content}{line_eol}"


def _unpin_raw_line_in_place(raw_line: str) -> str:
    """Remove a leading ``!`` pin prefix while preserving ``\\!`` escapes, raw aliases, separators, and comments."""
    body, line_eol = _split_line_body_and_eol(raw_line)
    leading_len = len(body) - len(body.lstrip(" "))
    leading_ws = body[:leading_len]
    content = body[leading_len:]
    if not content.startswith("!"):
        return raw_line
    rest = content[1:].lstrip(" ")
    if rest.startswith("!"):
        rest = f"\\{rest}"
    return f"{leading_ws}{rest}{line_eol}"


def _replace_term_case_in_place(raw_line: str, new_term: str) -> str:
    """Replace only the canonical term token on a valid line, preserving pin/escape, raw aliases, comments, and EOL.

    Falls back to ``_rewrite_raw_line_with_entry`` if unusual escaping or whitespace prevents exact in-place slicing.
    """
    parsed = _parse_valid_edit_line(raw_line)
    if parsed is None:
        return raw_line
    canon_term, parsed_aliases, parsed_pinned = parsed
    if canon_term == new_term:
        return raw_line

    body, line_eol = _split_line_body_and_eol(raw_line)
    leading_len = len(body) - len(body.lstrip(" "))
    leading_ws = body[:leading_len]
    content = body[leading_len:]

    m_comment = _INLINE_COMMENT_RE.search(content)
    if m_comment is not None:
        entry_part = content[: m_comment.start()]
        comment_suffix = content[m_comment.start() :]
    else:
        entry_part = content
        comment_suffix = ""

    if _ALIAS_SEPARATOR in entry_part:
        left_part, alias_body = entry_part.split(_ALIAS_SEPARATOR, 1)
        alias_suffix = f"{_ALIAS_SEPARATOR}{alias_body}"
    else:
        left_part = entry_part
        alias_suffix = ""

    pos = 0
    if left_part.startswith("!"):
        pos = 1
        while pos < len(left_part) and left_part[pos] == " ":
            pos += 1
    if left_part[pos:].startswith(r"\!"):
        pos += 1

    prefix = left_part[:pos]
    remainder = left_part[pos:]
    term_slice = remainder.rstrip(" ")
    trailing_ws = remainder[len(term_slice) :]

    if term_slice == canon_term:
        candidate = f"{leading_ws}{prefix}{new_term}{trailing_ws}{alias_suffix}{comment_suffix}{line_eol}"
        reparsed = _parse_valid_edit_line(candidate)
        if reparsed is not None and reparsed == (new_term, parsed_aliases, parsed_pinned):
            return candidate

    fallback = _rewrite_raw_line_with_entry(
        raw_line,
        HotwordEntry(term=new_term, aliases=parsed_aliases, pinned=parsed_pinned),
    )
    reparsed_fallback = _parse_valid_edit_line(fallback)
    if reparsed_fallback is not None and reparsed_fallback == (
        new_term,
        parsed_aliases,
        parsed_pinned,
    ):
        return fallback
    return raw_line


def _parse_edit_line_raw_parts(raw_line: str) -> tuple[str, tuple[str, ...], bool] | None:
    """Parse a physical line into ``(canon_term, raw_alias_tokens, pinned)`` without dropping self-aliases."""
    body, _ = _split_line_body_and_eol(raw_line)
    if any(ch in _UNICODE_LINE_SEPS for ch in body):
        return None
    cleaned = _strip_line_comment(body)
    if not cleaned or _parse_section_header(cleaned) is not None:
        return None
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
    try:
        term = validate_hotword_term(left)
    except ValueError:
        return None
    raw_pieces = (
        tuple(tok for piece in _ALIAS_SPLIT_RE.split(right_raw) if (tok := piece.strip(" ")))
        if right_raw is not None
        else ()
    )
    return term, raw_pieces, pinned


def _parse_valid_edit_line(raw_line: str) -> tuple[str, tuple[str, ...], bool] | None:
    """Parse a physical line using the same validity rules as the reader (returns None if non-entry/invalid)."""
    body, _ = _split_line_body_and_eol(raw_line)
    if any(ch in _UNICODE_LINE_SEPS for ch in body):
        return None
    cleaned = _strip_line_comment(body)
    if not cleaned or _parse_section_header(cleaned) is not None:
        return None
    try:
        return _parse_entry_cleaned_line(cleaned)
    except ValueError:
        return None


def _collect_raw_aliases_for_term(raw_lines: Sequence[str], term_low: str) -> set[str]:
    """Collect all normalized raw aliases declared across valid lines for ``term_low`` (incl. hidden/ambiguous/>5)."""
    found: set[str] = set()
    for raw_line in raw_lines:
        parsed = _parse_valid_edit_line(raw_line)
        if parsed is not None and normalize_hotword_key(parsed[0]) == term_low:
            for al in parsed[1]:
                found.add(normalize_hotword_key(al))
    return found


def _update_entry_lines_flat(
    raw_lines: list[str],
    *,
    pin_only_lows: set[str] | None = None,
    alias_append_by_low: Mapping[str, tuple[tuple[str, ...], bool]] | None = None,
) -> list[str]:
    """Update the first matching valid canonical line in place without dropping hidden/ambiguous/>5 raw aliases."""
    rem_pin = set(pin_only_lows or ())
    rem_alias = dict(alias_append_by_low or {})
    out: list[str] = []
    for raw_line in raw_lines:
        if rem_pin or rem_alias:
            parsed = _parse_valid_edit_line(raw_line)
            if parsed is not None:
                canon_term, line_raw_aliases, line_pinned = parsed
                low = normalize_hotword_key(canon_term)
                if low in rem_alias:
                    new_aliases, add_pin = rem_alias.pop(low)
                    merged_aliases: list[str] = []
                    seen_al: set[str] = set()
                    for al in (*line_raw_aliases, *new_aliases):
                        al_low = normalize_hotword_key(al)
                        if al_low not in seen_al:
                            seen_al.add(al_low)
                            merged_aliases.append(al)
                    merged_entry = HotwordEntry(
                        term=canon_term,
                        aliases=tuple(merged_aliases),
                        pinned=(line_pinned or add_pin),
                    )
                    out.append(_rewrite_raw_line_with_entry(raw_line, merged_entry))
                    continue
                if low in rem_pin:
                    rem_pin.remove(low)
                    out.append(_pin_raw_line_in_place(raw_line))
                    continue
        out.append(raw_line)
    return out


def _find_tier_insert_index(
    raw_lines: Sequence[str],
    *,
    target_tier: int,
    existing_entries: Mapping[str, HotwordEntry],
    pin_only_lows: set[str],
) -> int | None:
    """Return index of first valid line in ``target_tier`` (or first lower-priority tier if none), else None."""
    first_exact: int | None = None
    first_lower: int | None = None
    for idx, raw_line in enumerate(raw_lines):
        parsed = _parse_valid_edit_line(raw_line)
        if parsed is None:
            continue
        canon_term, line_raw_aliases, line_pinned = parsed
        low = normalize_hotword_key(canon_term)
        existing = existing_entries.get(low)
        eff_pinned = line_pinned or (low in pin_only_lows) or (existing.pinned if existing is not None else False)
        eff_aliased = bool(existing.aliases) if existing is not None else bool(line_raw_aliases)
        line_tier = 0 if eff_pinned else (1 if eff_aliased else 2)
        if line_tier == target_tier:
            first_exact = idx
            break
        if line_tier > target_tier and first_lower is None:
            first_lower = idx
    return first_exact if first_exact is not None else first_lower


def add_hotwords(
    path: str | Path,
    terms: Sequence[str],
    *,
    aliases: Sequence[str] = (),
    pin: bool = False,
    top: bool = False,
    env: Mapping[str, str] | None = None,
) -> HotwordsEditResult:
    """Add or update hotwords in flat ``personal.txt`` with directory-fd ``flock`` & bidirectional checks."""
    clean_terms = dedupe_hotwords_ci([validate_hotword_term(t) for t in terms])
    has_aliases = bool(aliases)
    if has_aliases and len(clean_terms) != 1:
        raise ValueError("mishearing aliases can only be specified when adding a single hotword term")

    target = Path(path)
    _inspect_writable_target(target)

    if not clean_terms:
        return HotwordsEditResult(path=target, changed=False)

    # Fail fast on alias syntax / length / >5 / self-conflict before acquiring lock.
    pre_aliases: tuple[str, ...] = ()
    pre_warnings: tuple[str, ...] = ()
    if has_aliases:
        pre_aliases, pre_warnings = validate_hotword_aliases(clean_terms[0], aliases)

    with _hotwords_edit_lock(target, env=env):
        st = _inspect_writable_target(target)
        if st is not None:
            existing_text, has_bom, eol, table, raw_alias_owners = _read_full_for_edit(target)
        else:
            existing_text, has_bom, eol = "", False, "\n"
            table = HotwordsTable(path=target, exists=False)
            raw_alias_owners = {}

        existing_entries = {normalize_hotword_key(e.term): e for e in table.entries}
        all_canonical_lows = set(existing_entries)

        # Bidirectional check 1: new canonical term must not collide with any existing alias (incl. hidden ambiguous)
        for term in clean_terms:
            t_low = normalize_hotword_key(term)
            owners = raw_alias_owners.get(t_low)
            if owners:
                other_owners = [o for o in owners if normalize_hotword_key(o) != t_low]
                if other_owners:
                    raise ValueError(
                        f"hotword {term!r} conflicts with existing mishearing alias of {other_owners[0]!r}"
                    )

        raw_lines = _split_physical_lines(existing_text, keepends=True) if existing_text else []
        pin_only_lows: set[str] = set()

        if has_aliases:
            term = clean_terms[0]
            term_low = normalize_hotword_key(term)
            other_canonical_lows = all_canonical_lows - {term_low}
            clean_aliases, warnings = validate_hotword_aliases(
                term,
                pre_aliases,
                existing_canonical_lows=other_canonical_lows,
            )
            # Bidirectional check 2: new aliases must not collide with any other entry's aliases (incl. hidden)
            for al in clean_aliases:
                owners = raw_alias_owners.get(normalize_hotword_key(al))
                if owners:
                    other_owners = [o for o in owners if normalize_hotword_key(o) != term_low]
                    if other_owners:
                        raise ValueError(
                            f"mishearing alias {al!r} conflicts with existing mishearing alias of {other_owners[0]!r}"
                        )

            existing_entry = existing_entries.get(term_low)
            if existing_entry is not None:
                existing_raw_al_lows = _collect_raw_aliases_for_term(raw_lines, term_low)
                new_aliases = tuple(
                    a for a in clean_aliases if normalize_hotword_key(a) not in existing_raw_al_lows
                )
                pin_upgrade = bool(pin and not existing_entry.pinned)
                if not new_aliases and not pin_upgrade:
                    return HotwordsEditResult(
                        path=target,
                        skipped=(term,),
                        changed=False,
                        warnings=warnings,
                    )
                if new_aliases:
                    total_alias_count = len(existing_raw_al_lows) + len(new_aliases)
                    if total_alias_count > MAX_HOTWORD_ALIASES:
                        raise ValueError(
                            f"too many mishearing aliases for {existing_entry.term!r}: "
                            f"{total_alias_count} exceeds maximum of {MAX_HOTWORD_ALIASES}"
                        )
                    new_raw_lines = _update_entry_lines_flat(
                        raw_lines,
                        alias_append_by_low={term_low: (new_aliases, pin)},
                    )
                else:
                    new_raw_lines = _update_entry_lines_flat(raw_lines, pin_only_lows={term_low})
                payload = (b"\xef\xbb\xbf" if has_bom else b"") + "".join(new_raw_lines).encode("utf-8")
                _atomic_write_bytes_0600(target, payload, env=env)
                return HotwordsEditResult(
                    path=target,
                    updated=(existing_entry.term,),
                    aliases_added=new_aliases,
                    pinned=(existing_entry.term,) if pin_upgrade else (),
                    changed=True,
                    warnings=warnings,
                )

            if len(existing_entries) + 1 > HOTWORDS_MAX_ENTRIES:
                raise ConfigError(
                    f"adding hotwords would exceed the {HOTWORDS_MAX_ENTRIES} entry limit"
                )
            new_entry = HotwordEntry(term=term, aliases=clean_aliases, pinned=pin)
            added_lines = [new_entry.format_line()]
            added = [term]
            updated_terms: list[str] = []
            skipped: list[str] = []
            aliases_added = clean_aliases
            pinned_terms = [term] if pin else []
        else:
            warnings = pre_warnings
            aliases_added = ()
            added = []
            updated_terms = []
            skipped = []
            pinned_terms = []
            for term in clean_terms:
                term_low = normalize_hotword_key(term)
                existing_entry = existing_entries.get(term_low)
                if existing_entry is not None:
                    if pin and not existing_entry.pinned:
                        pin_only_lows.add(term_low)
                        updated_terms.append(existing_entry.term)
                        pinned_terms.append(existing_entry.term)
                    else:
                        skipped.append(term)
                else:
                    added.append(term)
                    if pin:
                        pinned_terms.append(term)
            if not added and not updated_terms:
                return HotwordsEditResult(
                    path=target,
                    skipped=tuple(skipped),
                    changed=False,
                )
            if len(existing_entries) + len(added) > HOTWORDS_MAX_ENTRIES:
                raise ConfigError(
                    f"adding {len(added)} hotword(s) would exceed the {HOTWORDS_MAX_ENTRIES} entry limit"
                )
            added_lines = [HotwordEntry(term=t, pinned=pin).format_line() for t in added]

        new_raw_lines = (
            _update_entry_lines_flat(raw_lines, pin_only_lows=pin_only_lows)
            if pin_only_lows
            else list(raw_lines)
        )
        if added_lines:
            insert_idx: int | None = None
            if top:
                target_tier = 0 if pin else (1 if has_aliases else 2)
                insert_idx = _find_tier_insert_index(
                    new_raw_lines,
                    target_tier=target_tier,
                    existing_entries=existing_entries,
                    pin_only_lows=pin_only_lows,
                )
            if insert_idx is not None:
                new_raw_lines[insert_idx:insert_idx] = [f"{ln}{eol}" for ln in added_lines]
            else:
                if new_raw_lines and not new_raw_lines[-1].endswith("\n"):
                    new_raw_lines[-1] = new_raw_lines[-1] + eol
                new_raw_lines.extend(f"{ln}{eol}" for ln in added_lines)

        payload = (b"\xef\xbb\xbf" if has_bom else b"") + "".join(new_raw_lines).encode("utf-8")
        _atomic_write_bytes_0600(target, payload, env=env)
        return HotwordsEditResult(
            path=target,
            added=tuple(added),
            updated=tuple(updated_terms),
            skipped=tuple(skipped),
            changed=True,
            aliases_added=aliases_added,
            pinned=tuple(pinned_terms),
            warnings=warnings,
        )


def add_hotword(
    path: str | Path,
    term: str,
    *,
    aliases: Sequence[str] = (),
    pin: bool = False,
    top: bool = False,
    env: Mapping[str, str] | None = None,
) -> HotwordsEditResult:
    """Add or update a single hotword in flat ``personal.txt``."""
    return add_hotwords(path, [term], aliases=aliases, pin=pin, top=top, env=env)


def _parse_remove_aliases(aliases: Sequence[str]) -> tuple[str, ...]:
    """Validate and split alias arguments for ``remove --alias``; reject empty/blank values."""
    clean: list[str] = []
    seen_low: set[str] = set()
    for raw_item in aliases:
        if not isinstance(raw_item, str):
            raise ValueError(f"mishearing alias must be a string, got {type(raw_item).__name__}")
        if _has_forbidden_line_chars(raw_item):
            raise ValueError(f"mishearing alias contains newline or control characters: {raw_item!r}")
        item_tokens = [piece.strip() for piece in _ALIAS_SPLIT_RE.split(raw_item) if piece.strip()]
        if not item_tokens:
            raise ValueError("mishearing alias to remove must not be empty")
        for token in item_tokens:
            low = normalize_hotword_key(token)
            if low not in seen_low:
                seen_low.add(low)
                clean.append(token)
    return tuple(clean)


def remove_hotwords(
    path: str | Path,
    terms: Sequence[str],
    *,
    pin: bool = False,
    aliases: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> HotwordsEditResult:
    """Remove hotword lines, or strip ``!`` pins / specific ``<-`` aliases in place."""
    clean_terms = dedupe_hotwords_ci([validate_hotword_term(t) for t in terms])
    has_aliases = bool(aliases)
    clean_remove_aliases = _parse_remove_aliases(aliases) if has_aliases else ()
    if has_aliases and len(clean_terms) != 1:
        raise ValueError("mishearing aliases can only be removed from a single hotword term")

    target = Path(path)
    st_pre = _inspect_writable_target(target)

    if not clean_terms or st_pre is None:
        _ensure_hotwords_parent_dirs(target, env=env, create=False)
        return HotwordsEditResult(
            path=target,
            removed=(),
            not_found=tuple(clean_terms),
            changed=False,
        )

    partial_edit = bool(pin or has_aliases)
    target_alias_lows = {normalize_hotword_key(a) for a in clean_remove_aliases}

    with _hotwords_edit_lock(target, env=env):
        st = _inspect_writable_target(target)
        if st is None:
            return HotwordsEditResult(
                path=target,
                removed=(),
                not_found=tuple(clean_terms),
                changed=False,
            )
        existing_text, has_bom, _, _, _ = _read_full_for_edit(target)
        target_lows = {normalize_hotword_key(t) for t in clean_terms}
        raw_lines = _split_physical_lines(existing_text, keepends=True)

        if not partial_edit:
            removed_map: dict[str, str] = {}
            kept_raw_lines: list[str] = []
            changed = False

            for raw_line in raw_lines:
                parsed = _parse_valid_edit_line(raw_line)
                if parsed is not None:
                    canon_term = parsed[0]
                    if (low := normalize_hotword_key(canon_term)) in target_lows:
                        removed_map.setdefault(low, canon_term)
                        changed = True
                        continue
                kept_raw_lines.append(raw_line)

            removed = tuple(
                removed_map[k]
                for t in clean_terms
                if (k := normalize_hotword_key(t)) in removed_map
            )
            not_found = tuple(t for t in clean_terms if normalize_hotword_key(t) not in removed_map)

            if changed:
                payload = (b"\xef\xbb\xbf" if has_bom else b"") + "".join(kept_raw_lines).encode("utf-8")
                _atomic_write_bytes_0600(target, payload, env=env)

            return HotwordsEditResult(
                path=target,
                removed=removed,
                not_found=not_found,
                changed=changed,
            )

        found_map: dict[str, str] = {}
        updated_map: dict[str, str] = {}
        unpinned_map: dict[str, str] = {}
        aliases_removed_list: list[str] = []
        aliases_removed_seen: set[str] = set()
        out_raw_lines: list[str] = []
        changed = False

        for raw_line in raw_lines:
            parsed = _parse_edit_line_raw_parts(raw_line)
            if parsed is not None:
                canon_term, line_raw_aliases, line_pinned = parsed
                low = normalize_hotword_key(canon_term)
                if low in target_lows:
                    found_map.setdefault(low, canon_term)
                    did_unpin = bool(pin and line_pinned)
                    new_pinned = False if pin else line_pinned
                    if has_aliases:
                        kept_aliases: list[str] = []
                        removed_on_line: list[str] = []
                        for al in line_raw_aliases:
                            if normalize_hotword_key(al) in target_alias_lows:
                                removed_on_line.append(al.strip())
                            else:
                                kept_aliases.append(al)
                    else:
                        kept_aliases = list(line_raw_aliases)
                        removed_on_line = []

                    if did_unpin or removed_on_line:
                        if removed_on_line:
                            rewritten = _rewrite_raw_line_with_entry(
                                raw_line,
                                HotwordEntry(
                                    term=canon_term,
                                    aliases=tuple(kept_aliases),
                                    pinned=new_pinned,
                                ),
                            )
                        else:
                            rewritten = _unpin_raw_line_in_place(raw_line)
                        out_raw_lines.append(rewritten)
                        changed = True
                        updated_map.setdefault(low, canon_term)
                        if did_unpin:
                            unpinned_map.setdefault(low, canon_term)
                        for al in removed_on_line:
                            al_low = normalize_hotword_key(al)
                            if al_low not in aliases_removed_seen:
                                aliases_removed_seen.add(al_low)
                                aliases_removed_list.append(al)
                        continue
            out_raw_lines.append(raw_line)

        updated = tuple(
            updated_map[k] for t in clean_terms if (k := normalize_hotword_key(t)) in updated_map
        )
        unpinned = tuple(
            unpinned_map[k] for t in clean_terms if (k := normalize_hotword_key(t)) in unpinned_map
        )
        skipped = tuple(
            found_map[k]
            for t in clean_terms
            if (k := normalize_hotword_key(t)) in found_map and k not in updated_map
        )
        not_found = tuple(t for t in clean_terms if normalize_hotword_key(t) not in found_map)

        if changed:
            payload = (b"\xef\xbb\xbf" if has_bom else b"") + "".join(out_raw_lines).encode("utf-8")
            _atomic_write_bytes_0600(target, payload, env=env)

        return HotwordsEditResult(
            path=target,
            updated=updated,
            unpinned=unpinned,
            aliases_removed=tuple(aliases_removed_list),
            skipped=skipped,
            not_found=not_found,
            changed=changed,
        )


def remove_hotword(
    path: str | Path,
    term: str,
    *,
    pin: bool = False,
    aliases: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> HotwordsEditResult:
    """Remove a single hotword, or strip its ``!`` pin / specific ``<-`` aliases in place."""
    return remove_hotwords(path, [term], pin=pin, aliases=aliases, env=env)

