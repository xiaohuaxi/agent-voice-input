"""Codex Desktop session resolution via local thread catalog and state SQLite databases."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Mapping, Sequence

from . import _os_compat
from .cancel import CancelToken, OperationCancelled

from ._remote_probe import (
    _cwd_key,
    _is_path_under_dir,
    _is_unc_or_device_path_str,
    _is_win_drive_abs_path,
    _read_bounded_line,
    _safe_realpath,
)
from .app_scope import _strip_trailing_app_suffix
from .workspace_ctx import (
    SessionMatch,
    _compute_trunc_prefix,
    _effective_is_wsl,
    _get_sqlite_table_cols,
    _is_safe_agy_cid,
    _parse_iso_timestamp,
    _resolve_safe_data_dir,
    _validate_codex_local_cwd,
    is_wsl_slow_mount_path,
    open_readonly_sqlite,
)


_CODEX_DESKTOP_REJECT_TITLES: frozenset[str] = frozenset({
    "chatgpt",
    "codex",
    "new chat",
    "new conversation",
    "settings",
    "preferences",
    "welcome",
    "about",
    "search",
})
_CODEX_DESKTOP_APP_SUFFIXES: tuple[str, ...] = ("chatgpt", "codex")
_CODEX_DESKTOP_ORIGINATORS: tuple[str, ...] = ("Codex Desktop", "codex_work_desktop")

@dataclass(frozen=True)
class _CodexCatalogRow:
    thread_id: str
    display_title: str
    is_local: bool
    cwd: str
    rollout_path: str | None
    recency_ts: float
    updated_ts: float


def _validate_codex_rollout_meta(
    jsonl_path: str | Path, expected_thread_id: str
) -> bool:
    """Verify a Codex rollout's first line is a valid non-subagent ``session_meta`` matching ``expected_thread_id``."""
    want_tid = (expected_thread_id or "").strip().lower()
    if not want_tid:
        return False
    try:
        with open(jsonl_path, "rb") as f:
            first_line, exceeded = _read_bounded_line(f)
    except OSError:
        return False
    if not first_line or exceeded:
        return False
    try:
        obj = json.loads(first_line.decode("utf-8", errors="replace"))
    except ValueError:
        return False
    if not isinstance(obj, dict) or obj.get("type") != "session_meta":
        return False
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return False
    meta_id = str(payload.get("id") or "").strip().lower()
    if not meta_id or meta_id != want_tid:
        return False
    if bool(payload.get("is_subagent")) or bool(payload.get("parent_thread_id")):
        return False
    src = payload.get("source")
    if isinstance(src, Mapping):
        if "subagent" in src or any("subagent" in str(k).lower() for k in src):
            return False
    elif isinstance(src, str):
        s_low = src.strip().lower()
        if s_low == "subagent" or s_low.startswith("subagent:"):
            return False
    return True

def _split_abs_path_parts(raw: str) -> tuple[str, tuple[str, ...]] | None:
    s = (raw or "").strip()
    if not s or "\x00" in s or _is_unc_or_device_path_str(s):
        return None
    if _is_win_drive_abs_path(s):
        segs = tuple(seg for seg in s[2:].replace("\\", "/").split("/") if seg)
        return (f"{s[0].lower()}:", segs)
    if s.startswith("/"):
        segs = tuple(seg for seg in s.split("/") if seg)
        return ("/", segs)
    return None


def _extract_codex_rollout_rel_parts(
    raw_path: str,
    sessions_root: Path,
    *,
    wsl: bool,
    alias_roots: Sequence[Path] = (),
) -> tuple[str, ...] | None:
    """Resolve relative segments of ``raw_path`` under ``sessions_root`` or caller-supplied ``alias_roots`` without probing untrusted ancestors."""
    raw_split = _split_abs_path_parts(raw_path)
    if raw_split is None:
        return None
    t_pfx, t_segs = raw_split
    is_win_drive = t_pfx != "/"

    def _seg_eq(a: str, b: str) -> bool:
        return a.lower() == b.lower() if is_win_drive else a == b

    for cand_root in (sessions_root, *alias_roots):
        r_split = _split_abs_path_parts(str(cand_root))
        if r_split is None or r_split[0] != t_pfx:
            continue
        r_segs = r_split[1]
        if len(t_segs) <= len(r_segs):
            continue
        if all(_seg_eq(a, b) for a, b in zip(t_segs[: len(r_segs)], r_segs)):
            rel = t_segs[len(r_segs) :]
            return None if any(seg in (".", "..") for seg in rel) else rel

    canon_sessions = _resolve_safe_data_dir(sessions_root, wsl=wsl, check_base=True)
    if canon_sessions:
        r_split = _split_abs_path_parts(canon_sessions)
        if r_split is not None and r_split[0] == t_pfx and len(t_segs) > len(r_split[1]):
            r_segs = r_split[1]
            if all(_seg_eq(a, b) for a, b in zip(t_segs[: len(r_segs)], r_segs)):
                rel = t_segs[len(r_segs) :]
                return None if any(seg in (".", "..") for seg in rel) else rel
    return None


def _validate_codex_rollout_path(
    raw_path: str,
    sessions_root: Path,
    expected_thread_id: str,
    *,
    wsl: bool,
    alias_roots: Sequence[Path] = (),
) -> tuple[str, tuple[Path, os.stat_result] | None]:
    """Validate a Codex rollout file is non-symlink, non-empty, under ``sessions_root``, and has matching root ``session_meta``."""
    s = (raw_path or "").strip()
    if not s or "\x00" in s or _is_unc_or_device_path_str(s) or is_wsl_slow_mount_path(s, wsl=wsl):
        return "rejected", None
    rel_parts = _extract_codex_rollout_rel_parts(
        s, sessions_root, wsl=wsl, alias_roots=alias_roots
    )
    if not rel_parts:
        return "rejected", None
    dir_parts, file_name = rel_parts[:-1], rel_parts[-1]
    dir_status: list[str] = []
    safe_parent = _resolve_safe_data_dir(
        sessions_root,
        *dir_parts,
        wsl=wsl,
        check_base=True,
        status_out=dir_status,
    )
    if not safe_parent:
        return ("missing" if dir_status and dir_status[0] == "missing" else "rejected"), None
    rp = Path(safe_parent) / file_name
    try:
        lst = os.lstat(rp)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "rejected", None
    if _os_compat.is_reparse_link(lst) or not stat.S_ISREG(lst.st_mode) or lst.st_size <= 0:
        return "rejected", None
    if not _os_compat.is_owned_by_current_user(lst, path=rp):
        return "rejected", None
    real_rp = _safe_realpath(str(rp), wsl=wsl)
    if not real_rp:
        return "rejected", None
    real_rp_path = Path(real_rp)
    if not _is_path_under_dir(real_rp_path, sessions_root, wsl=wsl):
        return "rejected", None
    if not _validate_codex_rollout_meta(real_rp_path, expected_thread_id):
        return "rejected", None
    return "ok", (real_rp_path, lst)


def _find_codex_rollout_in_sessions(
    sessions_root: Path, thread_id: str, *, wsl: bool
) -> tuple[Path, os.stat_result] | None:
    """Lightweight bounded fallback scan under ``~/.codex/sessions/`` by ``thread_id``."""
    tid_low = thread_id.strip().lower()
    if not tid_low:
        return None
    best: tuple[float, Path, os.stat_result] | None = None

    def _walk(dir_path: Path, depth: int) -> None:
        nonlocal best
        if depth > 4:
            return
        subdirs: list[Path] = []
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    name = entry.name
                    if not name or name.startswith("."):
                        continue
                    try:
                        est = entry.stat(follow_symlinks=False)
                        if _os_compat.is_reparse_link(est):
                            continue
                        if stat.S_ISDIR(est.st_mode):
                            subdirs.append(Path(entry.path))
                            continue
                        if not stat.S_ISREG(est.st_mode):
                            continue
                    except OSError:
                        continue
                    nlow = name.lower()
                    if (
                        nlow == f"{tid_low}.jsonl"
                        or nlow.endswith(f"-{tid_low}.jsonl")
                        or nlow.endswith(f"_{tid_low}.jsonl")
                    ):
                        status, hit = _validate_codex_rollout_path(
                            entry.path, sessions_root, thread_id, wsl=wsl
                        )
                        if status == "ok" and hit is not None:
                            rp_path, rp_st = hit
                            if best is None or rp_st.st_mtime > best[0]:
                                best = (rp_st.st_mtime, rp_path, rp_st)
        except OSError:
            return
        subdirs.sort(key=lambda p: p.name, reverse=True)
        for sd in subdirs:
            _walk(sd, depth + 1)

    _walk(sessions_root, 0)
    return (best[1], best[2]) if best is not None else None


def _lookup_codex_state_rollout(
    codex_dir: Path,
    thread_id: str,
    *,
    wsl: bool,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> tuple[str, str]:
    """Query ``~/.codex/state_5.sqlite`` ``threads`` for ``rollout_path`` by ``id``.

    Distinguishes missing DB / absent row (``"missing"`` -> may scan ``sessions/``) from
    present-but-unverifiable DB (``"unverifiable"`` -> reject to avoid bypassing ``archived=1``).
    """
    if cancel_token is not None and cancel_token.is_cancelled():
        raise OperationCancelled(cancel_token.reason or "cancelled")
    codex_dir_str = str(codex_dir)
    if _is_unc_or_device_path_str(codex_dir_str) or is_wsl_slow_mount_path(codex_dir_str, wsl=wsl):
        return "unverifiable", ""
    try:
        dir_lst = os.lstat(codex_dir)
    except FileNotFoundError:
        return "missing", ""
    except OSError:
        return "unverifiable", ""
    if _os_compat.is_reparse_link(dir_lst) or not stat.S_ISDIR(dir_lst.st_mode):
        return "unverifiable", ""
    state_db = codex_dir / "state_5.sqlite"
    if not os.path.lexists(state_db):
        return "missing", ""
    try:
        with open_readonly_sqlite(
            state_db, wsl=wsl, deadline=deadline, cancel_token=cancel_token
        ) as conn:
            if conn is None:
                return "unverifiable", ""
            cols = _get_sqlite_table_cols(conn, "threads")
            if "id" not in cols or "rollout_path" not in cols or "archived" not in cols:
                return "unverifiable", ""
            with contextlib.closing(
                conn.execute(
                    "SELECT rollout_path, COALESCE(archived, 0) FROM threads WHERE id = ?",
                    (thread_id,),
                )
            ) as cur:
                row = cur.fetchone()
    except (sqlite3.Error, OSError, TimeoutError):
        return "unverifiable", ""
    if row is None:
        return "missing", ""
    try:
        is_archived = int(row[1] or 0) != 0
    except (TypeError, ValueError):
        return "unverifiable", ""
    if is_archived:
        return "archived", ""
    rp = str(row[0] or "").strip()
    return ("found", rp) if rp else ("missing", "")


def _resolve_codex_rollout_for_thread(
    codex_dir: Path,
    thread_id: str,
    *,
    explicit_rollout_path: str | None = None,
    wsl: bool,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
    alias_sessions_roots: Sequence[Path] = (),
) -> tuple[Path, os.stat_result] | None:
    if cancel_token is not None and cancel_token.is_cancelled():
        raise OperationCancelled(cancel_token.reason or "cancelled")
    if not _is_safe_agy_cid(thread_id):
        return None
    safe_sessions = _resolve_safe_data_dir(codex_dir, "sessions", wsl=wsl, check_base=True)
    if not safe_sessions:
        return None
    sessions_root = Path(safe_sessions)
    all_alias_roots = (codex_dir / "sessions", *alias_sessions_roots)

    if explicit_rollout_path is not None:
        rp_str = explicit_rollout_path.strip()
        if rp_str:
            status, hit = _validate_codex_rollout_path(
                rp_str, sessions_root, thread_id, wsl=wsl, alias_roots=all_alias_roots
            )
            if status == "ok":
                return hit
            if status == "rejected":
                return None
        return _find_codex_rollout_in_sessions(sessions_root, thread_id, wsl=wsl)

    db_status, db_rp = _lookup_codex_state_rollout(
        codex_dir, thread_id, wsl=wsl, deadline=deadline, cancel_token=cancel_token
    )
    if db_status in ("archived", "unverifiable"):
        return None
    if db_status == "found":
        status, hit = _validate_codex_rollout_path(
            db_rp, sessions_root, thread_id, wsl=wsl, alias_roots=all_alias_roots
        )
        if status == "ok":
            return hit
        if status == "rejected":
            return None
    return _find_codex_rollout_in_sessions(sessions_root, thread_id, wsl=wsl)


def _query_codex_catalog_rows(
    db_path: Path,
    *,
    wsl: bool,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> list[_CodexCatalogRow]:
    """Read all non-missing rows from ``~/.codex/sqlite/codex.db`` ``local_thread_catalog``."""
    if cancel_token is not None and cancel_token.is_cancelled():
        raise OperationCancelled(cancel_token.reason or "cancelled")
    try:
        with open_readonly_sqlite(
            db_path, wsl=wsl, deadline=deadline, cancel_token=cancel_token
        ) as conn:
            if conn is None:
                return []
            cols = _get_sqlite_table_cols(conn, "local_thread_catalog")
            id_col = "thread_id" if "thread_id" in cols else ("id" if "id" in cols else "")
            if (
                not id_col
                or "display_title" not in cols
                or "source_kind" not in cols
                or "host_id" not in cols
                or "cwd" not in cols
            ):
                return []
            sel_src = "source_kind"
            sel_host = "host_id"
            sel_cwd = "cwd"
            rec_col = next(
                (
                    c
                    for c in (
                        "source_recency_at",
                        "recency_at",
                        "recency_ts",
                        "recency_at_ms",
                        "last_active_at",
                    )
                    if c in cols
                ),
                "",
            )
            upd_col = next(
                (
                    c
                    for c in (
                        "updated_at",
                        "updated_ts",
                        "updated_at_ms",
                        "last_modified_at",
                        "created_at",
                    )
                    if c in cols
                ),
                "",
            )
            sel_rec = rec_col if rec_col else "0"
            sel_upd = upd_col if upd_col else "0"
            wheres = ["COALESCE(display_title, '') != ''"]
            if "missing_candidate" in cols:
                wheres.insert(0, "COALESCE(missing_candidate, 0) = 0")
            sql = (
                f"SELECT {id_col}, display_title, {sel_src}, {sel_host}, {sel_cwd}, "
                f"{sel_rec}, {sel_upd} FROM local_thread_catalog WHERE {' AND '.join(wheres)}"
            )
            with contextlib.closing(conn.execute(sql)) as cur:
                raw_rows = cur.fetchall()
    except (sqlite3.Error, OSError, TimeoutError):
        return []

    out: list[_CodexCatalogRow] = []
    for raw_tid, raw_title, raw_src, raw_host, raw_cwd, raw_rec, raw_upd in raw_rows:
        tid = str(raw_tid or "").strip()
        title = str(raw_title or "").strip()
        if not title:
            continue
        src_kind = str(raw_src or "").strip().lower()
        host_id = str(raw_host or "").strip().lower()
        cwd_str = str(raw_cwd or "").strip()
        is_local = src_kind != "chatgpt" and host_id == "local" and bool(cwd_str) and bool(tid)
        out.append(
            _CodexCatalogRow(
                thread_id=tid,
                display_title=title,
                is_local=is_local,
                cwd=cwd_str,
                rollout_path=None,
                recency_ts=_parse_iso_timestamp(raw_rec),
                updated_ts=_parse_iso_timestamp(raw_upd),
            )
        )
    return out


def _query_codex_state_desktop_rows(
    db_path: Path,
    *,
    wsl: bool,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> list[_CodexCatalogRow]:
    """Fallback query against ``~/.codex/state_5.sqlite`` ``threads`` when ``codex.db`` is absent."""
    if cancel_token is not None and cancel_token.is_cancelled():
        raise OperationCancelled(cancel_token.reason or "cancelled")
    try:
        with open_readonly_sqlite(
            db_path, wsl=wsl, deadline=deadline, cancel_token=cancel_token
        ) as conn:
            if conn is None:
                return []
            cols = _get_sqlite_table_cols(conn, "threads")
            title_col = "name" if "name" in cols else ("title" if "title" in cols else "")
            if (
                not title_col
                or "id" not in cols
                or "cwd" not in cols
                or "originator" not in cols
                or "archived" not in cols
            ):
                return []
            sel_rp = "rollout_path" if "rollout_path" in cols else "''"
            rec_col = next(
                (c for c in ("recency_at_ms", "source_recency_at", "recency_at") if c in cols),
                "",
            )
            upd_col = next(
                (c for c in ("updated_at_ms", "updated_at", "created_at") if c in cols),
                "",
            )
            sel_rec = rec_col if rec_col else "0"
            sel_upd = upd_col if upd_col else "0"
            wheres = [
                "COALESCE(archived, 0) = 0",
                f"COALESCE({title_col}, '') != ''",
                "originator IN (?, ?)",
            ]
            sql = (
                f"SELECT id, {title_col}, cwd, {sel_rp}, {sel_rec}, {sel_upd} "
                f"FROM threads WHERE {' AND '.join(wheres)}"
            )
            with contextlib.closing(conn.execute(sql, _CODEX_DESKTOP_ORIGINATORS)) as cur:
                raw_rows = cur.fetchall()
    except (sqlite3.Error, OSError, TimeoutError):
        return []

    out: list[_CodexCatalogRow] = []
    for raw_tid, raw_title, raw_cwd, raw_rp, raw_rec, raw_upd in raw_rows:
        tid = str(raw_tid or "").strip()
        title = str(raw_title or "").strip()
        if not tid or not title:
            continue
        cwd_str = str(raw_cwd or "").strip()
        out.append(
            _CodexCatalogRow(
                thread_id=tid,
                display_title=title,
                is_local=bool(cwd_str),
                cwd=cwd_str,
                rollout_path=str(raw_rp or "").strip(),
                recency_ts=_parse_iso_timestamp(raw_rec),
                updated_ts=_parse_iso_timestamp(raw_upd),
            )
        )
    return out


def _collect_codex_title_candidates(
    rows: Sequence[_CodexCatalogRow], search_titles: Sequence[str]
) -> list[tuple[_CodexCatalogRow, bool]]:
    """Collect all rows matching any title variant by exact title or truncated prefix.

    Merges both tiers before cloud veto and cross-repo uniqueness checks so any candidate
    that could explain the displayed title participates in safety vetoes; exact matches
    still rank ahead of truncated prefix matches after all safety checks pass.
    """
    by_idx: dict[int, tuple[_CodexCatalogRow, bool]] = {}
    for raw_t in search_titles:
        t = (raw_t or "").strip()
        if not t:
            continue
        trunc_prefix = _compute_trunc_prefix(t)
        for idx, row in enumerate(rows):
            if row.display_title == t:
                by_idx[idx] = (row, True)
            elif (
                idx not in by_idx
                and trunc_prefix
                and row.display_title.startswith(trunc_prefix)
                and len(row.display_title) > len(trunc_prefix)
            ):
                by_idx[idx] = (row, False)
    return list(by_idx.values())


def _query_codex_archived_thread_ids(
    codex_dir: Path,
    thread_ids: Sequence[str],
    *,
    wsl: bool,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> set[str] | None:
    """Batch-query ``state_5.sqlite`` ``threads`` for ``archived != 0`` among ``thread_ids``.

    Returns ``None`` if ``state_5.sqlite`` is absent or unreadable (caller falls back to
    single-candidate ``_resolve_codex_rollout_for_thread`` verification).
    """
    if cancel_token is not None and cancel_token.is_cancelled():
        raise OperationCancelled(cancel_token.reason or "cancelled")
    unique_ids = list(dict.fromkeys(tid for tid in thread_ids if tid))
    if not unique_ids:
        return set()
    codex_dir_str = str(codex_dir)
    if _is_unc_or_device_path_str(codex_dir_str) or is_wsl_slow_mount_path(codex_dir_str, wsl=wsl):
        return None
    try:
        dir_lst = os.lstat(codex_dir)
    except OSError:
        return None
    if _os_compat.is_reparse_link(dir_lst) or not stat.S_ISDIR(dir_lst.st_mode):
        return None
    state_db = codex_dir / "state_5.sqlite"
    if not os.path.lexists(state_db):
        return None
    archived: set[str] = set()
    try:
        with open_readonly_sqlite(
            state_db, wsl=wsl, deadline=deadline, cancel_token=cancel_token
        ) as conn:
            if conn is None:
                return None
            cols = _get_sqlite_table_cols(conn, "threads")
            if "id" not in cols or "archived" not in cols:
                return None
            for i in range(0, len(unique_ids), 500):
                batch = unique_ids[i : i + 500]
                placeholders = ",".join("?" for _ in batch)
                with contextlib.closing(
                    conn.execute(
                        f"SELECT id, COALESCE(archived, 0) FROM threads WHERE id IN ({placeholders})",
                        batch,
                    )
                ) as cur:
                    for raw_id, raw_arch in cur.fetchall():
                        try:
                            if int(raw_arch or 0) != 0:
                                archived.add(str(raw_id or ""))
                        except (TypeError, ValueError):
                            return None
    except (sqlite3.Error, OSError, TimeoutError):
        return None
    return archived


def resolve_codex_desktop_session_by_title(
    window_title: str,
    *,
    home: Path | None = None,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> SessionMatch | None:
    """Resolve a local-repo Codex Desktop thread by window title via ``~/.codex/sqlite/codex.db`` (or ``state_5.sqlite`` fallback).

    Explicitly returns ``None`` whenever any matching candidate is a cloud/non-local conversation
    or when local candidates span multiple distinct repositories.
    """
    if cancel_token is not None and cancel_token.is_cancelled():
        raise OperationCancelled(cancel_token.reason or "cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        return None
    win_title = (window_title or "").strip()
    if not win_title or win_title.lower() in _CODEX_DESKTOP_REJECT_TITLES:
        return None
    eff_env = os.environ if env is None else env
    eff_home = home if home is not None else Path(_os_compat.resolve_env_home(eff_env) or Path.home())
    eff_wsl = _effective_is_wsl(wsl, env)

    safe_codex_dir = _resolve_safe_data_dir(eff_home, ".codex", wsl=eff_wsl)
    if not safe_codex_dir:
        return None
    codex_dir = Path(safe_codex_dir)

    sqlite_dir = codex_dir / "sqlite"
    codex_db_path = sqlite_dir / "codex.db"
    from_codex_db = False
    try:
        sqlite_lst = os.lstat(sqlite_dir)
    except FileNotFoundError:
        sqlite_lst = None
    except OSError:
        return None
    if sqlite_lst is not None:
        # Reject reparse/non-dir sqlite/ before touching codex.db and never bypass to state_5.sqlite.
        if _os_compat.is_reparse_link(sqlite_lst) or not stat.S_ISDIR(sqlite_lst.st_mode):
            return None
        try:
            os.lstat(codex_db_path)
            from_codex_db = True
        except FileNotFoundError:
            from_codex_db = False
        except OSError:
            return None
    if from_codex_db:
        # Present codex.db is authoritative: lock/corruption/missing columns must fail closed (never bypass cloud veto).
        rows = _query_codex_catalog_rows(
            codex_db_path, wsl=eff_wsl, deadline=deadline, cancel_token=cancel_token
        )
    else:
        rows = _query_codex_state_desktop_rows(
            codex_dir / "state_5.sqlite", wsl=eff_wsl, deadline=deadline, cancel_token=cancel_token
        )
    if not rows:
        return None

    search_titles = [win_title]
    stripped_title = _strip_trailing_app_suffix(
        win_title, _CODEX_DESKTOP_APP_SUFFIXES, allow_tight_dash=True
    )
    if (
        stripped_title
        and stripped_title != win_title
        and stripped_title.lower() not in _CODEX_DESKTOP_REJECT_TITLES
    ):
        search_titles.append(stripped_title)

    pool = _collect_codex_title_candidates(rows, search_titles)
    if not pool:
        return None
    # Cloud / non-local veto takes priority over recency and exact-vs-prefix across all matched candidates.
    if any(not row.is_local for row, _ in pool):
        return None

    # Require all matched local candidates to converge to a single validated local workspace directory.
    validated: list[tuple[_CodexCatalogRow, bool, str]] = []
    distinct_cwds: set[str] = set()
    for row, is_exact in pool:
        safe_cwd = _validate_codex_local_cwd(row.cwd, home=eff_home, wsl=eff_wsl, env=eff_env)
        if not safe_cwd:
            return None
        validated.append((row, is_exact, safe_cwd))
        distinct_cwds.add(_cwd_key(safe_cwd))
    if len(distinct_cwds) != 1:
        return None

    if from_codex_db and len(validated) > 1:
        archived_ids = _query_codex_archived_thread_ids(
            codex_dir,
            [row.thread_id for row, _, _ in validated],
            wsl=eff_wsl,
            deadline=deadline,
            cancel_token=cancel_token,
        )
        if archived_ids is not None:
            validated = [item for item in validated if item[0].thread_id not in archived_ids]
            if not validated:
                return None

    chosen, _, safe_cwd = max(
        validated,
        key=lambda item: (
            1 if item[1] else 0,
            item[0].recency_ts or item[0].updated_ts,
            item[0].updated_ts,
        ),
    )

    resolved = _resolve_codex_rollout_for_thread(
        codex_dir,
        chosen.thread_id,
        explicit_rollout_path=chosen.rollout_path,
        wsl=eff_wsl,
        deadline=deadline,
        cancel_token=cancel_token,
        alias_sessions_roots=(eff_home / ".codex" / "sessions",),
    )
    if resolved is None:
        return None
    rp_path, rp_stat = resolved
    return SessionMatch(
        cli="codex",
        session_id=chosen.thread_id,
        jsonl_path=str(rp_path),
        cwd=safe_cwd,
        matched_by="codex_desktop_db",
        jsonl_mtime=rp_stat.st_mtime,
    )
