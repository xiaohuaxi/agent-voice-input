"""Antigravity IDE desktop session resolution, evidence loading, and prior discovery."""
from __future__ import annotations

from collections import OrderedDict
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import posixpath
import re
import sqlite3
import stat
import threading
import time
from typing import Any, BinaryIO, Mapping
import urllib.parse

from . import workspace_ctx
from .cancel import CancelToken, OperationCancelled

from ._remote_probe import (
    COLD_START_TOP_K,
    DEFAULT_REFINER_CONTEXT_MAX_CHARS,
    _BROAD_SYSTEM_DIRS_LOW,
    _clean_jsonl_file,
    _cwd_match_rank,
    _is_agy_subagent,
    _is_broad_or_unsafe_workspace_dir,
    _is_path_under_dir,
    _normalize_cwd,
    _read_bounded_line,
    _reslice_slim_candidate,
    _safe_realpath,
    _stat_file_fingerprint,
    build_slim_prior_candidate,
)
from .app_scope import _VSCODE_REJECT_TITLES
from .workspace_ctx import (
    SessionMatch,
    _compute_trunc_prefix,
    _decode_structured_workspace_uri,
    _decode_vscode_remote_wsl_path,
    _effective_is_wsl,
    _get_sqlite_table_cols,
    _guard_readonly_sqlite,
    _is_safe_agy_cid,
    _parse_iso_timestamp,
    _resolve_safe_local_dir,
    is_wsl_slow_mount_path,
)


_AGY_IDE_ACTIVE_WINDOW_SEC: float = 21600.0
_AGY_IDE_MAX_CANDIDATES: int = 16
_AGY_IDE_TAIL_SCAN_BYTES: int = 131072
_AGY_TOOL_PATH_KEYS: frozenset[str] = frozenset({
    "absolutepath", "cwd", "directorypath", "path", "searchdirectory", "targetfile",
    "file_path", "filepath", "directory", "target_directory", "workdir",
})
_AGY_URI_RE = re.compile(r"(?:file|vscode-remote)://[^\s\"'<>)\]`]+", re.IGNORECASE)
_AGY_IDE_WS_CWD_RE = re.compile(
    r"(?:Command Working Directory:\s*|Active Workspaces:\s*\r?\n-\s*)((?:/|~/|[A-Za-z][A-Za-z0-9+.-]*://)[^\r\n<]+)"
)
_AGY_IDE_ACTIVE_WS_BLOCK_RE = re.compile(
    r"Active Workspaces:\s*\r?\n((?:-\s*[^\r\n<]+(?:\r?\n|$))+)"
)
_AGY_IDE_ACTIVE_WS_ITEM_RE = re.compile(
    r"^-\s*((?:/|~/|[A-Za-z][A-Za-z0-9+.-]*://)[^\r\n<]+)$"
)
_AGY_ABS_PATH_RE = re.compile(
    r"(?:^|[\s\"':=\[({`])(?<!://)(/(?:[A-Za-z0-9._\u0080-\uffff-]+/)+[A-Za-z0-9._\u0080-\uffff-]+)"
)


@dataclass(frozen=True)
class _AgyIdeEvidence:
    ws_uris: tuple[str, ...]
    sys_cwds: tuple[str, ...]
    l2_paths: tuple[str, ...]
    l3_paths: tuple[str, ...]


_AGY_REMOTE_URI_SENTINEL = "::remote_workspace::"
_AGY_BRAIN_EVIDENCE_LOCK = threading.Lock()
_AGY_BRAIN_EVIDENCE_CACHE: OrderedDict[tuple[Any, ...], _AgyIdeEvidence] = OrderedDict()
_AGY_BRAIN_EVIDENCE_MAX = 64

def _decode_agy_uri_or_path(
    raw: str,
    home: Path,
    *,
    keep_remote_sentinel: bool = False,
    strip_prose: bool = False,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    s = (raw or "").strip()
    if strip_prose:
        s = s.rstrip(".,;:")
    if not s:
        return ""
    low = s.lower()
    if low.startswith("file://"):
        try:
            parsed = urllib.parse.urlsplit(s)
        except ValueError:
            return ""
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return _AGY_REMOTE_URI_SENTINEL if keep_remote_sentinel else ""
        s = urllib.parse.unquote(parsed.path or "")
    elif low.startswith("vscode-remote://"):
        try:
            parsed = urllib.parse.urlsplit(s)
        except ValueError:
            return ""
        eff_wsl = _effective_is_wsl(wsl, env)
        decoded_wsl = _decode_vscode_remote_wsl_path(parsed, wsl=eff_wsl, env=env)
        if not decoded_wsl:
            return _AGY_REMOTE_URI_SENTINEL if keep_remote_sentinel else ""
        s = decoded_wsl
    elif s.startswith("~/"):
        s = str(home / s[2:])
    elif not s.startswith("/") and "://" in s:
        try:
            parsed = urllib.parse.urlsplit(s)
        except ValueError:
            return ""
        if parsed.scheme and keep_remote_sentinel:
            return _AGY_REMOTE_URI_SENTINEL
        return ""
    elif not s.startswith("/"):
        return ""
    if strip_prose and "#L" in s:
        s = s.split("#L", 1)[0]
    # Preserve raw '..' segments here so _safe_realpath resolves symlinks before '..' in POSIX order.
    return _normalize_cwd(s) if s.startswith("/") else ""


def _canonical_evidence_path(cand_path: str, *, wsl: bool) -> str:
    """Canonicalize an evidence path safely (resolving symlinks before ``..`` without touching ``/mnt/``)."""
    if cand_path == _AGY_REMOTE_URI_SENTINEL:
        return ""
    return _safe_realpath(cand_path, wsl=wsl)


def _path_is_within_ws(cand_path: str, safe_ws: str, *, wsl: bool) -> bool:
    canon = _canonical_evidence_path(cand_path, wsl=wsl)
    return bool(canon and (canon == safe_ws or canon.startswith(safe_ws + "/")))


def _l1_matches_workspace(safe_ws: str, cand_path: str, home: Path, *, wsl: bool) -> bool:
    canon = _canonical_evidence_path(cand_path, wsl=wsl)
    if not canon:
        return False
    if canon == safe_ws:
        return True
    if not _is_broad_or_unsafe_workspace_dir(canon, home, wsl=wsl) and safe_ws.startswith(canon + "/"):
        return True
    return not _is_broad_or_unsafe_workspace_dir(safe_ws, home, wsl=wsl) and canon.startswith(safe_ws + "/")


def _is_agy_noise_path(cand_path: str, home: Path, *, wsl: bool = False) -> bool:
    if cand_path == _AGY_REMOTE_URI_SENTINEL:
        return False
    norm = posixpath.normpath(_normalize_cwd(cand_path)) if cand_path else ""
    if not norm or norm.lower() in _BROAD_SYSTEM_DIRS_LOW:
        return True
    h_norm = posixpath.normpath(_normalize_cwd(str(home)))
    h_real = _safe_realpath(h_norm, wsl=wsl)
    for h_base in {p for p in (h_norm, h_real) if p}:
        if norm == h_base:
            return True
        if norm.startswith(h_base + "/"):
            for sub in (".gemini", ".claude", ".codex", ".agents", ".harness", ".cache", ".local", "Library"):
                sub_dir = f"{h_base}/{sub}"
                if norm == sub_dir or norm.startswith(sub_dir + "/"):
                    return True
            return norm.startswith(h_base + "/.") and "/" not in norm[len(h_base) + 2 :]
    return norm.lower().startswith(
        ("/tmp/", "/private/", "/var/", "/usr/", "/etc/", "/system/", "/library/", "/applications/")
    )


def _extract_paths_from_metadata_block(
    meta_text: str,
    home: Path,
    *,
    wsl: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for raw_val in (
        *(m.group(0) for m in _AGY_URI_RE.finditer(meta_text)),
        *(m.group(1) for m in _AGY_ABS_PATH_RE.finditer(_AGY_URI_RE.sub(" ", meta_text))),
    ):
        if (
            p := _decode_agy_uri_or_path(raw_val, home, strip_prose=True, wsl=wsl, env=env)
        ) and p not in seen:
            seen.add(p)
            paths.append(p)
    return paths


def _extract_tool_call_paths(
    obj: Mapping[str, Any],
    home: Path,
    *,
    wsl: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    raw_calls = obj.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    out: list[str] = []
    for tc in raw_calls:
        if not isinstance(tc, Mapping):
            continue
        fn_obj = tc.get("function")
        arg_sources = [tc.get("args"), tc.get("arguments"), tc.get("input"), fn_obj.get("arguments") if isinstance(fn_obj, Mapping) else None]
        for raw_args in arg_sources:
            args_map: Mapping[str, Any] | None = raw_args if isinstance(raw_args, Mapping) else None
            if args_map is None and isinstance(raw_args, str) and raw_args.lstrip().startswith("{"):
                try:
                    parsed = json.loads(raw_args)
                    args_map = parsed if isinstance(parsed, Mapping) else None
                except ValueError:
                    pass
            if args_map is None:
                continue
            for k, v in args_map.items():
                if str(k).strip().lower() not in _AGY_TOOL_PATH_KEYS:
                    continue
                vals = (v,) if isinstance(v, str) else (v[:8] if isinstance(v, list) else ())
                for item in vals:
                    if isinstance(item, str) and (p := _decode_agy_uri_or_path(item, home, wsl=wsl, env=env)):
                        out.append(p)
    return out


def _read_bounded_jsonl_dicts(f: BinaryIO, *, max_lines: int = 0) -> list[dict[str, Any]]:
    objs: list[dict[str, Any]] = []
    seen = 0
    while max_lines <= 0 or seen < max_lines:
        raw_ln, exceeded = _read_bounded_line(f, max_bytes=524288)
        if not raw_ln:
            break
        seen += 1
        if exceeded or not raw_ln.strip():
            continue
        try:
            obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(obj, dict):
            objs.append(obj)
    return objs


def _load_agy_ide_evidence(
    cid_dir: Path,
    tp: Path,
    st: os.stat_result,
    home: Path,
    *,
    wsl: bool = False,
    env: Mapping[str, str] | None = None,
) -> _AgyIdeEvidence:
    sub_dir = cid_dir / ".system_generated" / "subagents"
    sub_files: list[Path] = []
    sub_sig: list[tuple[str, int, int]] = []
    safe_sub_dir = _resolve_safe_local_dir(str(sub_dir), wsl=wsl)
    if safe_sub_dir:
        try:
            sub_entries: list[tuple[str, Path]] = []
            with os.scandir(safe_sub_dir) as sit:
                for entry in sit:
                    if entry.name.endswith(".json"):
                        sub_entries.append((entry.name, Path(entry.path)))
            sub_entries.sort(key=lambda pair: pair[0])
            for name, sf in sub_entries[:16]:
                safe_sf = _safe_realpath(str(sf), wsl=wsl)
                if not safe_sf or not os.path.isfile(safe_sf):
                    continue
                try:
                    sst = os.stat(safe_sf)
                except OSError:
                    continue
                sub_files.append(Path(safe_sf))
                sub_sig.append((name, sst.st_mtime_ns, sst.st_size))
        except OSError:
            pass
    src_env = os.environ if env is None else env
    cur_distro = (src_env.get("WSL_DISTRO_NAME") or "").strip().lower() if wsl else ""
    cache_key = (str(tp), st.st_mtime_ns, st.st_size, tuple(sub_sig), bool(wsl), cur_distro)
    with _AGY_BRAIN_EVIDENCE_LOCK:
        if (cached := _AGY_BRAIN_EVIDENCE_CACHE.get(cache_key)) is not None:
            _AGY_BRAIN_EVIDENCE_CACHE.move_to_end(cache_key)
            return cached

    ws_uris: list[str] = []
    sys_cwds: list[str] = []

    def _add_unique(dst: list[str], raw_u: str, *, keep_remote: bool = False) -> None:
        if (
            p := _decode_agy_uri_or_path(raw_u, home, keep_remote_sentinel=keep_remote, wsl=wsl, env=env)
        ) and p not in dst:
            dst.append(p)

    for sf, (_, _, sf_size) in zip(sub_files, sub_sig):
        if sf_size > 262144:
            continue
        try:
            sdata = json.loads(sf.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        raw_uris = (sdata.get("workspaceUris") or sdata.get("workspace_uris")) if isinstance(sdata, Mapping) else None
        if isinstance(raw_uris, list):
            for u in raw_uris:
                raw_u = u if isinstance(u, str) else (u.get("uri") or u.get("path") if isinstance(u, Mapping) else "")
                if isinstance(raw_u, str):
                    _add_unique(ws_uris, raw_u, keep_remote=True)

    records: list[dict[str, Any]] = []
    try:
        with open(tp, "rb") as f:
            records = _read_bounded_jsonl_dicts(f, max_lines=32)
            for obj in records[:8]:
                if isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                    _add_unique(sys_cwds, obj["cwd"], keep_remote=True)
                # Never extract workspace CWD from USER_EXPLICIT prose (users often paste logs from other repos).
                if obj.get("source") == "SYSTEM":
                    c_str = obj.get("content")
                    if isinstance(c_str, str) and ("Working Directory:" in c_str or "Active Workspaces:" in c_str):
                        for m_ws in _AGY_IDE_WS_CWD_RE.finditer(c_str):
                            _add_unique(sys_cwds, m_ws.group(1), keep_remote=True)
                        for m_aw in _AGY_IDE_ACTIVE_WS_BLOCK_RE.finditer(c_str):
                            for line in m_aw.group(1).splitlines():
                                m_item = _AGY_IDE_ACTIVE_WS_ITEM_RE.match(line.strip())
                                if not m_item:
                                    break
                                _add_unique(sys_cwds, m_item.group(1), keep_remote=True)
            head_end = f.tell()
            if st.st_size > head_end:
                seek_to = max(head_end, st.st_size - _AGY_IDE_TAIL_SCAN_BYTES)
                f.seek(seek_to)
                if seek_to > head_end:
                    _read_bounded_line(f, max_bytes=524288)  # Drop partial mid-record prefix
                records.extend(_read_bounded_jsonl_dicts(f))
    except OSError:
        pass

    l2_paths: list[str] = []
    for rec in reversed(records):
        if rec.get("source") == "USER_EXPLICIT" or rec.get("type") == "USER_INPUT":
            content = rec.get("content")
            if isinstance(content, str) and (pos := content.find("<ADDITIONAL_METADATA")) >= 0:
                if extracted := _extract_paths_from_metadata_block(content[pos:], home, wsl=wsl, env=env):
                    l2_paths = extracted
                    break

    l3_paths = [
        p
        for rec in records
        if rec.get("source") == "MODEL" or rec.get("type") == "PLANNER_RESPONSE"
        for p in _extract_tool_call_paths(rec, home, wsl=wsl, env=env)
    ]

    ev = _AgyIdeEvidence(tuple(ws_uris), tuple(sys_cwds), tuple(l2_paths), tuple(l3_paths))
    with _AGY_BRAIN_EVIDENCE_LOCK:
        _AGY_BRAIN_EVIDENCE_CACHE[cache_key] = ev
        _AGY_BRAIN_EVIDENCE_CACHE.move_to_end(cache_key)
        while len(_AGY_BRAIN_EVIDENCE_CACHE) > _AGY_BRAIN_EVIDENCE_MAX:
            _AGY_BRAIN_EVIDENCE_CACHE.popitem(last=False)
    return ev


def _classify_agy_evidence_for_workspace(
    ev: _AgyIdeEvidence, safe_ws: str, home: Path, *, wsl: bool = False
) -> str:
    if not safe_ws:
        return "unknown"

    for tier_paths in (ev.ws_uris, ev.sys_cwds):
        if tier_paths:
            if any(_l1_matches_workspace(safe_ws, p, home, wsl=wsl) for p in tier_paths):
                return "match"
            if any(not _is_agy_noise_path(p, home, wsl=wsl) for p in tier_paths):
                return "other"

    if ev.l2_paths:
        m_in = sum(1 for p in ev.l2_paths if _path_is_within_ws(p, safe_ws, wsl=wsl))
        m_out = sum(
            1 for p in ev.l2_paths
            if not _path_is_within_ws(p, safe_ws, wsl=wsl) and not _is_agy_noise_path(p, home, wsl=wsl)
        )
        if m_in > m_out:
            return "match"
        if m_out > m_in:
            return "other"

    in_ws = sum(1 for p in ev.l3_paths if _path_is_within_ws(p, safe_ws, wsl=wsl))
    out_ws = sum(
        1 for p in ev.l3_paths
        if not _path_is_within_ws(p, safe_ws, wsl=wsl) and not _is_agy_noise_path(p, home, wsl=wsl)
    )
    total = in_ws + out_ws
    if in_ws >= 2 and total > 0 and (in_ws / total) >= 0.6:
        return "match"
    return "other" if (out_ws >= 2 and out_ws > in_ws) else "unknown"

_AGY_DESKTOP_REJECT_TITLES: frozenset[str] = _VSCODE_REJECT_TITLES | frozenset({
    "new conversation",
    "new chat",
})

def _iter_agy_ide_roots(home: Path) -> tuple[Path, Path]:
    """Return desktop Antigravity roots, strictly isolated from ``~/.gemini/antigravity-cli``."""
    return (home / ".gemini" / "antigravity", home / ".gemini" / "antigravity-ide")

def _resolve_agy_ide_transcript(
    root: Path,
    cid: str,
    *,
    wsl: bool,
    require_uid_match: bool = False,
) -> tuple[Path, os.stat_result] | None:
    if not _is_safe_agy_cid(cid):
        return None
    real_broot = _resolve_safe_local_dir(str(root / "brain"), wsl=wsl)
    if not real_broot:
        return None
    broot_path = Path(real_broot)
    cid_dir = broot_path / cid
    try:
        cid_lst = os.lstat(cid_dir)
    except OSError:
        return None
    if not stat.S_ISDIR(cid_lst.st_mode):
        return None
    logs_dir = cid_dir / ".system_generated" / "logs"
    for cand_name in ("transcript_full.jsonl", "transcript.jsonl"):
        cand_tp = logs_dir / cand_name
        try:
            tp_lst = os.lstat(cand_tp)
        except OSError:
            continue
        if not stat.S_ISREG(tp_lst.st_mode) or tp_lst.st_size <= 0:
            continue
        if require_uid_match and hasattr(os, "getuid") and tp_lst.st_uid != os.getuid():
            continue
        if not _is_path_under_dir(cand_tp, broot_path, wsl=wsl):
            continue
        if _is_agy_subagent(cand_tp):
            return None
        return cand_tp, tp_lst
    return None


def _stat_agy_annotation_mtime(root: Path, cid: str) -> float:
    if not _is_safe_agy_cid(cid):
        return 0.0
    try:
        lst = os.lstat(root / "annotations" / f"{cid}.pbtxt")
    except OSError:
        return 0.0
    return float(lst.st_mtime) if stat.S_ISREG(lst.st_mode) else 0.0

def _open_agy_ide_db_ro(
    root: Path,
    *,
    wsl: bool,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
    raise_on_error: bool = False,
) -> sqlite3.Connection | None:
    """Open ``<root>/conversation_summaries.db`` read-only without ``immutable=1`` (WAL-safe)."""
    return workspace_ctx._open_readonly_sqlite(
        root / "conversation_summaries.db",
        wsl=wsl,
        deadline=deadline,
        cancel_token=cancel_token,
        raise_on_error=raise_on_error,
    )


def _is_transient_agy_sqlite_error(exc: BaseException) -> bool:
    """Distinguish transient SQLite lock/busy/IO errors from deterministic corruption or schema errors."""
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    if not isinstance(exc, sqlite3.Error):
        return False
    msg = str(exc).lower()
    if any(
        tok in msg
        for tok in (
            "not a database",
            "malformed",
            "corrupt",
            "no such table",
            "no such column",
            "file is encrypted",
        )
    ):
        return False
    if isinstance(exc, sqlite3.OperationalError):
        return True
    return any(tok in msg for tok in ("locked", "busy", "timeout", "i/o error", "disk i/o"))


def _get_agy_db_table_cols(conn: sqlite3.Connection) -> set[str]:
    return _get_sqlite_table_cols(conn, "conversation_summaries")


def _query_agy_ide_db_title_rows(
    root: Path,
    *,
    wsl: bool,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> tuple[list[tuple[str, str, str, Any]], bool]:
    """Read all non-CLI, root-level desktop conversation rows for Python-side Unicode title matching.

    Returns ``(rows, db_ok)`` where ``db_ok=False`` indicates ``conversation_summaries.db`` exists
    on disk (including as a symlink) but could not be opened/queried or lacks required columns.
    """
    if cancel_token is not None and cancel_token.is_cancelled():
        raise OperationCancelled(cancel_token.reason or "cancelled")
    db_path = root / "conversation_summaries.db"
    if not os.path.lexists(db_path):
        return [], True
    if deadline is None and cancel_token is None:
        conn = _open_agy_ide_db_ro(root, wsl=wsl)
    else:
        conn = _open_agy_ide_db_ro(root, wsl=wsl, deadline=deadline, cancel_token=cancel_token)
    if conn is None:
        return [], False
    try:
        with _guard_readonly_sqlite(conn, deadline=deadline, cancel_token=cancel_token) as gconn:
            cols = _get_agy_db_table_cols(gconn)
            if "conversation_id" not in cols or "title" not in cols:
                return [], False
            sel_ws = "workspace_uris" if "workspace_uris" in cols else "''"
            sel_lmt = "last_modified_time" if "last_modified_time" in cols else "''"
            wheres: list[str] = []
            if "source" in cols:
                wheres.append("COALESCE(source, '') != 'CORTEX_TRAJECTORY_SOURCE_CLI'")
            if "parent_conversation_id" in cols:
                wheres.append("COALESCE(parent_conversation_id, '') = ''")
            if "nesting_depth" in cols:
                wheres.append("COALESCE(nesting_depth, 0) = 0")
            if "agent_name" in cols:
                wheres.append("COALESCE(agent_name, '') != 'avi-refiner'")
            wheres.append("COALESCE(title, '') != ''")
            sql = (
                f"SELECT conversation_id, title, {sel_ws}, {sel_lmt} "
                f"FROM conversation_summaries WHERE {' AND '.join(wheres)}"
            )
            with contextlib.closing(gconn.execute(sql)) as cur:
                return (
                    [
                        (str(r[0] or ""), str(r[1] or ""), str(r[2] or ""), r[3])
                        for r in cur.fetchall()
                    ],
                    True,
                )
    except (sqlite3.Error, OSError, TimeoutError):
        return [], False

def _normalize_unresolved_agy_uri(raw_u: str) -> str:
    s = (raw_u or "").strip().rstrip("/")
    if not s:
        return ""
    try:
        parts = urllib.parse.urlsplit(s)
    except ValueError:
        return s
    if parts.scheme:
        scheme = parts.scheme.lower()
        netloc = urllib.parse.unquote(parts.netloc or "").lower()
        path = posixpath.normpath(urllib.parse.unquote(parts.path or "")) if parts.path else ""
        return f"{scheme}://{netloc}{path}"
    return s


def _parse_agy_db_workspace_uris(
    raw_ws_uris: Any, home: Path, *, wsl: bool, env: Mapping[str, str] | None = None
) -> tuple[bool, list[str], list[str]]:
    """Return ``(has_raw_entries, local_safe_dirs, unresolved_uris)`` from DB ``workspace_uris`` JSON."""
    if not isinstance(raw_ws_uris, str):
        return False, [], []
    s = raw_ws_uris.strip()
    if not s:
        return False, [], []
    try:
        parsed = json.loads(s)
    except ValueError:
        return False, [], []
    if not isinstance(parsed, list):
        return False, [], []
    has_raw = False
    out: list[str] = []
    unresolved: list[str] = []
    for item in parsed:
        raw_u = item if isinstance(item, str) else (
            item.get("uri") or item.get("path") if isinstance(item, Mapping) else ""
        )
        if not isinstance(raw_u, str) or not raw_u.strip():
            continue
        has_raw = True
        decoded = _decode_structured_workspace_uri(raw_u, wsl=wsl, env=env)
        if decoded:
            safe_dir = _resolve_safe_local_dir(decoded, wsl=wsl)
            if safe_dir and not _is_broad_or_unsafe_workspace_dir(safe_dir, home, wsl=wsl):
                if safe_dir not in out:
                    out.append(safe_dir)
                continue
        norm_u = _normalize_unresolved_agy_uri(raw_u)
        if norm_u and norm_u not in unresolved:
            unresolved.append(norm_u)
    return has_raw, out, unresolved


def _classify_agy_db_prior_workspace(
    raw_ws_uris: Any,
    safe_ws: str,
    home: Path,
    *,
    wsl: bool,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, bool]:
    """Return ``(has_raw_entries, matches_strict_single_workspace)`` for prior discovery.

    Syntax-malformed URI entries (empty or raising ``ValueError`` in ``urllib.parse.urlsplit``)
    are ignored rather than treated as conflicting workspaces, while any valid non-matching URI
    (remote URI, other local repo, nonexistent path, or broad/unsafe directory) rejects the row.
    Symlink aliases pointing to the same canonical local directory collapse to one workspace.
    """
    if not isinstance(raw_ws_uris, str):
        return False, False
    s = raw_ws_uris.strip()
    if not s:
        return False, False
    try:
        parsed = json.loads(s)
    except ValueError:
        return False, False
    if not isinstance(parsed, list):
        return False, False

    has_raw = False
    safe_dirs: set[str] = set()
    has_conflict = False
    for item in parsed:
        raw_u = item if isinstance(item, str) else (
            item.get("uri") or item.get("path") if isinstance(item, Mapping) else ""
        )
        if not isinstance(raw_u, str):
            continue
        raw_s = raw_u.strip()
        if not raw_s:
            continue
        has_raw = True
        try:
            urllib.parse.urlsplit(raw_s)
        except ValueError:
            continue
        decoded = _decode_structured_workspace_uri(raw_s, wsl=wsl, env=env)
        if decoded:
            safe_dir = _resolve_safe_local_dir(decoded, wsl=wsl)
            if safe_dir and not _is_broad_or_unsafe_workspace_dir(safe_dir, home, wsl=wsl):
                safe_dirs.add(safe_dir)
                continue
        has_conflict = True

    if has_conflict or len(safe_dirs) != 1:
        return has_raw, False
    only_dir = next(iter(safe_dirs))
    return has_raw, _cwd_match_rank(safe_ws, only_dir, home, wsl=wsl) == 2


def _scan_agy_ide_db_for_prior(
    root: Path,
    safe_ws: str,
    home: Path,
    *,
    wsl: bool,
    excl_low: str,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
    db_status_out: list[str] | None = None,
) -> tuple[list[tuple[float, str, Path]], set[str], bool]:
    """Scan all DB rows under ``root`` for exact ``safe_ws`` prior candidates and authoritative DB vetoes.

    Returns ``(matched_rows, vetoed_cids, db_ok)`` where ``db_ok=False`` indicates
    ``conversation_summaries.db`` exists on disk but failed to open/query (or hit ``deadline``)
    so the caller must fail closed for that root (skip legacy ``brain/`` fallback).
    Optional ``db_status_out`` receives one of ``"absent"``, ``"ok"``, ``"transient_error"``,
    ``"permanent_error"``, or ``"scan_incomplete"``.
    """
    def _set_status(st_val: str) -> None:
        if db_status_out is not None:
            db_status_out.append(st_val)

    if cancel_token is not None and cancel_token.is_cancelled():
        _set_status("scan_incomplete")
        raise OperationCancelled(cancel_token.reason or "cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        _set_status("scan_incomplete")
        return [], set(), False
    db_path = root / "conversation_summaries.db"
    if not os.path.lexists(db_path):
        _set_status("absent")
        return [], set(), True
    if is_wsl_slow_mount_path(str(db_path), wsl=wsl):
        _set_status("permanent_error")
        return [], set(), False
    try:
        db_lst = os.lstat(db_path)
    except OSError:
        _set_status("transient_error")
        return [], set(), False
    if not stat.S_ISREG(db_lst.st_mode):
        _set_status("permanent_error")
        return [], set(), False

    try:
        if deadline is None and cancel_token is None:
            conn = _open_agy_ide_db_ro(root, wsl=wsl, raise_on_error=True)
        else:
            conn = _open_agy_ide_db_ro(
                root, wsl=wsl, deadline=deadline, cancel_token=cancel_token, raise_on_error=True
            )
    except OperationCancelled:
        _set_status("scan_incomplete")
        raise
    except TimeoutError:
        _set_status(
            "scan_incomplete"
            if (deadline is not None and time.monotonic() >= deadline)
            else "transient_error"
        )
        return [], set(), False
    except (sqlite3.Error, OSError) as exc:
        _set_status("transient_error" if _is_transient_agy_sqlite_error(exc) else "permanent_error")
        return [], set(), False

    if conn is None:
        _set_status(
            "scan_incomplete"
            if (deadline is not None and time.monotonic() >= deadline)
            else "permanent_error"
        )
        return [], set(), False

    matched_rows: list[tuple[float, str, Path]] = []
    vetoed_cids: set[str] = set()
    try:
        with _guard_readonly_sqlite(conn, deadline=deadline, cancel_token=cancel_token) as gconn:
            cols = _get_agy_db_table_cols(gconn)
            if "conversation_id" not in cols:
                _set_status("permanent_error")
                return [], set(), False
            sel_ws = "workspace_uris" if "workspace_uris" in cols else "''"
            sel_src = "source" if "source" in cols else "''"
            sel_parent = "parent_conversation_id" if "parent_conversation_id" in cols else "''"
            sel_depth = "nesting_depth" if "nesting_depth" in cols else "0"
            sel_agent = "agent_name" if "agent_name" in cols else "''"
            sql = (
                f"SELECT conversation_id, {sel_ws}, {sel_src}, {sel_parent}, {sel_depth}, {sel_agent} "
                "FROM conversation_summaries"
            )
            with contextlib.closing(gconn.execute(sql)) as cur:
                rows = cur.fetchall()
    except OperationCancelled:
        _set_status("scan_incomplete")
        raise
    except TimeoutError:
        _set_status(
            "scan_incomplete"
            if (deadline is not None and time.monotonic() >= deadline)
            else "transient_error"
        )
        return [], set(), False
    except (sqlite3.Error, OSError) as exc:
        _set_status("transient_error" if _is_transient_agy_sqlite_error(exc) else "permanent_error")
        return [], set(), False

    seen_matched: set[str] = set()
    for row_idx, (raw_cid, raw_ws_uris, raw_src, raw_parent, raw_depth, raw_agent) in enumerate(rows):
        if (row_idx & 31) == 0:
            if cancel_token is not None and cancel_token.is_cancelled():
                _set_status("scan_incomplete")
                raise OperationCancelled(cancel_token.reason or "cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                _set_status("scan_incomplete")
                return matched_rows, vetoed_cids, False
        cid = str(raw_cid or "").strip()
        cid_low = cid.lower()
        if not cid:
            continue
        src = str(raw_src or "").strip()
        parent_cid = str(raw_parent or "").strip()
        agent_name = str(raw_agent or "").strip()
        try:
            depth = int(raw_depth or 0)
        except (TypeError, ValueError):
            depth = 1
        if (
            src == "CORTEX_TRAJECTORY_SOURCE_CLI"
            or bool(parent_cid)
            or depth != 0
            or agent_name == "avi-refiner"
        ):
            vetoed_cids.add(cid_low)
            continue

        has_raw, is_exact_single = _classify_agy_db_prior_workspace(
            str(raw_ws_uris or ""), safe_ws, home, wsl=wsl, env=env
        )
        if is_exact_single:
            vetoed_cids.add(cid_low)
            if cid_low == excl_low or cid_low in seen_matched:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                _set_status("scan_incomplete")
                return matched_rows, vetoed_cids, False
            resolved = _resolve_agy_ide_transcript(root, cid, wsl=wsl, require_uid_match=True)
            if resolved is not None:
                tp, st = resolved
                seen_matched.add(cid_low)
                matched_rows.append((st.st_mtime, cid, tp))
        elif has_raw:
            # DB explicitly binds this conversation to another workspace, multi-workspace, or remote URI;
            # block legacy brain/ fallback from resurrecting it.
            vetoed_cids.add(cid_low)

    _set_status("ok")
    return matched_rows, vetoed_cids, True


def resolve_antigravity_ide_session_by_title(
    window_title: str,
    *,
    home: Path | None = None,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
    veto_out: list[str] | None = None,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> SessionMatch | None:
    """Resolve an Antigravity 2.0 standalone desktop conversation directly by window title via ``conversation_summaries.db``."""
    if cancel_token is not None and cancel_token.is_cancelled():
        raise OperationCancelled(cancel_token.reason or "cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        return None
    win_title = (window_title or "").strip()
    if not win_title or win_title.lower() in _AGY_DESKTOP_REJECT_TITLES:
        return None
    eff_env = os.environ if env is None else env
    eff_home = home if home is not None else Path((eff_env.get("HOME") or "").strip() or Path.home())
    eff_wsl = _effective_is_wsl(wsl, env)

    def _veto(reason: str) -> None:
        if veto_out is not None:
            veto_out.append(reason)

    trunc_prefix = _compute_trunc_prefix(win_title)
    is_truncated_title = win_title.endswith("...") or win_title.endswith("\u2026")

    # Collect ALL title-matching DB rows across every root BEFORE checking transcripts so
    # brand-new sessions without transcripts yet still participate in cross-repo ambiguity vetoes.
    matched_rows: list[tuple[Path, str, str, Any, bool]] = []
    seen_keys: set[tuple[Path, str]] = set()

    for root in _iter_agy_ide_roots(eff_home):
        if cancel_token is not None and cancel_token.is_cancelled():
            raise OperationCancelled(cancel_token.reason or "cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            _veto("db_error")
            return None
        real_root = _resolve_safe_local_dir(str(root), wsl=eff_wsl)
        if not real_root:
            continue
        root_path = Path(real_root)
        rows, db_ok = _query_agy_ide_db_title_rows(
            root_path, wsl=eff_wsl, deadline=deadline, cancel_token=cancel_token
        )
        if not db_ok:
            _veto("db_error")
            return None
        for raw_cid, raw_title, raw_ws_uris, raw_lmt in rows:
            cid = raw_cid.strip()
            db_title = raw_title.strip()
            if not cid or not db_title:
                continue
            is_exact = db_title == win_title
            is_prefix = (
                not is_exact
                and bool(trunc_prefix)
                and db_title.startswith(trunc_prefix)
                and len(db_title) > len(trunc_prefix)
            )
            if not is_exact and not is_prefix:
                continue
            row_key = (root_path, cid.lower())
            if row_key in seen_keys:
                continue
            seen_keys.add(row_key)
            matched_rows.append((root_path, cid, raw_ws_uris, raw_lmt, is_exact))

    if not matched_rows:
        return None

    if not is_truncated_title:
        exact_only = [r for r in matched_rows if r[4]]
        if exact_only:
            matched_rows = exact_only

    if len(matched_rows) == 1:
        row = matched_rows[0]
        resolved = _resolve_agy_ide_transcript(row[0], row[1], wsl=eff_wsl)
        if resolved is None:
            _veto("no_transcript")
            return None
        tp, tp_st = resolved
        _, ws_dirs, _ = _parse_agy_db_workspace_uris(
            row[2], eff_home, wsl=eff_wsl, env=eff_env
        )
        ws_cwd = ws_dirs[0] if ws_dirs else ""
        prior_eligible = bool(ws_cwd) and _classify_agy_db_prior_workspace(
            row[2], ws_cwd, eff_home, wsl=eff_wsl, env=eff_env
        )[1]
        return SessionMatch(
            cli="agy",
            session_id=row[1],
            jsonl_path=str(tp),
            cwd=ws_cwd,
            matched_by="ide_db_title",
            jsonl_mtime=tp_st.st_mtime,
            cold_start_prior_eligible=prior_eligible,
        )

    # Multi-row match: verify full normalized workspace set (including unresolved roots) across ALL
    # matched DB rows (including rows without transcripts yet) before filtering by transcript availability.
    distinct_ws_sets: set[tuple[frozenset[str], frozenset[str]]] = set()
    parsed_rows: list[tuple[Path, str, list[str], Any]] = []
    for root_path, cid, raw_ws_uris, raw_lmt, _is_exact in matched_rows:
        has_raw, item_ws_dirs, item_unresolved = _parse_agy_db_workspace_uris(
            raw_ws_uris, eff_home, wsl=eff_wsl, env=eff_env
        )
        if has_raw and not item_ws_dirs:
            _veto("ambiguous_workspace")
            return None
        distinct_ws_sets.add((frozenset(item_ws_dirs), frozenset(item_unresolved)))
        parsed_rows.append((root_path, cid, item_ws_dirs, raw_lmt))
    if len(distinct_ws_sets) != 1:
        _veto("ambiguous_workspace")
        return None

    transcript_cands: list[tuple[Path, str, Path, os.stat_result, list[str], Any]] = []
    for root_path, cid, item_ws_dirs, raw_lmt in parsed_rows:
        resolved = _resolve_agy_ide_transcript(root_path, cid, wsl=eff_wsl)
        if resolved is None:
            continue
        tp, tp_st = resolved
        transcript_cands.append((root_path, cid, tp, tp_st, item_ws_dirs, raw_lmt))
    if not transcript_cands:
        _veto("no_transcript")
        return None

    def _cand_sort_key(
        item: tuple[Path, str, Path, os.stat_result, list[str], Any]
    ) -> tuple[float, float, float, float]:
        ann_mtime = _stat_agy_annotation_mtime(item[0], item[1])
        db_lmt = _parse_iso_timestamp(item[5])
        tp_mtime = float(item[3].st_mtime)
        return (max(ann_mtime, db_lmt, tp_mtime), ann_mtime, db_lmt, tp_mtime)

    chosen = max(transcript_cands, key=_cand_sort_key)
    ws_cwd = chosen[4][0] if chosen[4] else ""
    prior_eligible = bool(ws_cwd) and all(
        _classify_agy_db_prior_workspace(r[2], ws_cwd, eff_home, wsl=eff_wsl, env=eff_env)[1]
        for r in matched_rows
    )
    return SessionMatch(
        cli="agy",
        session_id=chosen[1],
        jsonl_path=str(chosen[2]),
        cwd=ws_cwd,
        matched_by="ide_db_title",
        jsonl_mtime=chosen[3].st_mtime,
        cold_start_prior_eligible=prior_eligible,
    )

def resolve_antigravity_ide_session(
    workspace_cwd: str,
    *,
    home: Path,
    now_ts: float | None = None,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> SessionMatch | None:
    """Match an active desktop Antigravity IDE ``brain/<cid>`` conversation to ``workspace_cwd``."""
    eff_wsl = _effective_is_wsl(wsl, env)
    safe_ws = _resolve_safe_local_dir(workspace_cwd, wsl=eff_wsl)
    if not safe_ws or _is_broad_or_unsafe_workspace_dir(safe_ws, home, wsl=eff_wsl):
        return None
    eff_now = time.time() if now_ts is None else float(now_ts)

    # Strictly isolate from CLI ~/.gemini/antigravity-cli/brain.
    raw_cands: list[tuple[float, str, Path, Path, os.stat_result]] = []
    seen_cids: set[str] = set()
    for broot in (r / "brain" for r in _iter_agy_ide_roots(home)):
        real_broot = _resolve_safe_local_dir(str(broot), wsl=eff_wsl)
        if not real_broot:
            continue
        try:
            with os.scandir(real_broot) as bit:
                for entry in bit:
                    cid = entry.name.strip().lower()
                    if not cid or cid.startswith(".") or cid in seen_cids:
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    cid_dir = Path(entry.path)
                    logs_dir = cid_dir / ".system_generated" / "logs"
                    tp: Path | None = None
                    for cand_name in ("transcript_full.jsonl", "transcript.jsonl"):
                        cand_tp = logs_dir / cand_name
                        if eff_wsl:
                            safe_tp = _safe_realpath(str(cand_tp), wsl=True)
                            if safe_tp and os.path.isfile(safe_tp):
                                tp = cand_tp
                                break
                        elif cand_tp.is_file():
                            tp = cand_tp
                            break
                    if tp is None:
                        continue
                    try:
                        st = tp.stat()
                    except OSError:
                        continue
                    if st.st_size > 0 and (eff_now - st.st_mtime) <= _AGY_IDE_ACTIVE_WINDOW_SEC:
                        seen_cids.add(cid)
                        raw_cands.append((st.st_mtime, cid, cid_dir, tp, st))
        except OSError:
            continue

    raw_cands.sort(key=lambda item: item[0], reverse=True)
    matched = 0
    for mtime, cid, cid_dir, tp, st in raw_cands[:64]:
        if _is_agy_subagent(tp):
            continue
        matched += 1
        ev = _load_agy_ide_evidence(cid_dir, tp, st, home, wsl=eff_wsl, env=env)
        if _classify_agy_evidence_for_workspace(ev, safe_ws, home, wsl=eff_wsl) == "match":
            return SessionMatch(
                cli="agy",
                session_id=cid,
                jsonl_path=str(tp),
                cwd=safe_ws,
                matched_by="ide_brain",
                jsonl_mtime=mtime,
                cold_start_prior_eligible=_agy_ide_evidence_matches_exact_workspace(
                    ev, safe_ws, home, wsl=eff_wsl
                ),
            )
        if matched >= _AGY_IDE_MAX_CANDIDATES:
            break
    return None


def _agy_ide_evidence_matches_exact_workspace(
    ev: _AgyIdeEvidence, safe_ws: str, home: Path, *, wsl: bool = False
) -> bool:
    """Require explicit ``workspaceUris`` or system ``cwd`` strict single-workspace exact match (rank == 2).

    Never uses L2/L3 path guesses. Rejects multi-workspace sessions (distinct local repos,
    remote sentinels, nonexistent paths, or broad/unsafe directories); symlink aliases of the
    same canonical local directory collapse to one workspace.
    """
    if not safe_ws:
        return False
    explicit_paths = (*ev.ws_uris, *ev.sys_cwds)
    if not explicit_paths:
        return False
    canon_dirs: set[str] = set()
    for p in explicit_paths:
        if p == _AGY_REMOTE_URI_SENTINEL:
            return False
        safe_dir = _resolve_safe_local_dir(p, wsl=wsl)
        if not safe_dir or _is_broad_or_unsafe_workspace_dir(safe_dir, home, wsl=wsl):
            return False
        canon_dirs.add(safe_dir)
    if len(canon_dirs) != 1:
        return False
    only_dir = next(iter(canon_dirs))
    return _cwd_match_rank(safe_ws, only_dir, home, wsl=wsl) == 2


def _load_agy_ide_prior_slim_cached(
    tp: Path,
    *,
    cid: str,
    safe_ws: str,
    mtime: float,
    max_chars: int,
    wsl: bool,
    file_cache: Any = None,
    deadline: float | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Parse an AGY IDE transcript into a slim prior candidate with optional fingerprint caching."""
    tp_str = str(tp)
    safe_tp = _safe_realpath(tp_str, wsl=wsl) or tp_str
    fp_before = _stat_file_fingerprint(safe_tp)
    if fp_before is not None and file_cache is not None:
        cached = file_cache.get("agy_ide", safe_tp, fp_before[0], fp_before[1])
        if cached is not None:
            kind = cached.get("kind")
            if kind == "reject":
                return None, False
            cached_slim = cached.get("slim")
            if kind == "slim" and isinstance(cached_slim, Mapping):
                out = _reslice_slim_candidate(cached_slim, max_chars)
                out["cwd"] = safe_ws
                out["session_id"] = cid.lower()
                out["jsonl_path"] = tp_str
                out["jsonl_mtime"] = float(fp_before[2])
                return out, False

    clean_inc: list[bool] = []
    turns, _, _ = _clean_jsonl_file(
        "agy", tp_str, home=None, deadline=deadline, incomplete_out=clean_inc
    )
    if clean_inc:
        return None, True
    fp_after = _stat_file_fingerprint(safe_tp)
    stable_fp = (
        fp_before is not None
        and fp_after is not None
        and fp_after[:2] == fp_before[:2]
    )
    full_slim = build_slim_prior_candidate(
        cli="agy",
        session_id=cid,
        jsonl_path=tp_str,
        cwd=safe_ws,
        jsonl_mtime=float(fp_after[2] if fp_after is not None else mtime),
        turns=turns,
        max_chars=DEFAULT_REFINER_CONTEXT_MAX_CHARS,
    )
    if full_slim is None:
        if stable_fp and file_cache is not None:
            file_cache.put("agy_ide", safe_tp, fp_after[0], fp_after[1], {"kind": "reject"})
        return None, False
    if stable_fp and file_cache is not None:
        file_cache.put(
            "agy_ide",
            safe_tp,
            fp_after[0],
            fp_after[1],
            {
                "kind": "slim",
                "session_id": full_slim["session_id"],
                "cwd": safe_ws,
                "slim": full_slim,
            },
        )
    return _reslice_slim_candidate(full_slim, max_chars), False


def discover_antigravity_ide_prior_sessions(
    workspace_cwd: str,
    *,
    home: Path,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
    max_keep: int = COLD_START_TOP_K + 2,
    exclude_session_id: str = "",
    max_chars: int = DEFAULT_REFINER_CONTEXT_MAX_CHARS,
    file_cache: Any = None,
    status_out: list[str] | None = None,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> list[dict[str, Any]]:
    """Discover historical desktop Antigravity IDE ``brain/<cid>`` sessions for exact ``workspace_cwd``.

    Strictly isolated to ``~/.gemini/antigravity`` and ``~/.gemini/antigravity-ide``
    with no age limit, excluding subagents, multi-workspace sessions, and broad/unsafe workspaces.
    Combines Antigravity 2.0 ``conversation_summaries.db`` ``workspace_uris`` matches
    and legacy ``brain/<cid>`` L1 workspace evidence.
    """
    if cancel_token is not None and cancel_token.is_cancelled():
        if status_out is not None:
            status_out.append("scan_incomplete")
        raise OperationCancelled(cancel_token.reason or "cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        if status_out is not None:
            status_out.append("scan_incomplete")
        return []
    eff_wsl = _effective_is_wsl(wsl, env)
    safe_ws = _resolve_safe_local_dir(workspace_cwd, wsl=eff_wsl)
    if not safe_ws or _is_broad_or_unsafe_workspace_dir(safe_ws, home, wsl=eff_wsl):
        if status_out is not None:
            status_out.append("complete")
        return []

    # Zero-overhead fast path: skip all SQLite / scandir work when no AGY IDE root holds a DB or brain/.
    active_roots: list[tuple[Path, bool, bool]] = []
    seen_roots: set[Path] = set()
    for root in _iter_agy_ide_roots(home):
        if not os.path.lexists(root):
            continue
        real_root = _resolve_safe_local_dir(str(root), wsl=eff_wsl)
        if not real_root:
            continue
        root_path = Path(real_root)
        if root_path in seen_roots:
            continue
        seen_roots.add(root_path)
        has_db = os.path.lexists(root_path / "conversation_summaries.db")
        has_brain = os.path.lexists(root_path / "brain")
        if has_db or has_brain:
            active_roots.append((root_path, has_db, has_brain))
    if not active_roots:
        if status_out is not None:
            status_out.append("complete")
        return []

    excl_low = (exclude_session_id or "").strip().lower()

    parsed: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    budget_cut = False
    has_transient_error = False

    # 1. Antigravity 2.0 standalone desktop: exact single-workspace matches & authoritative per-root DB vetoes
    db_cands: list[tuple[float, str, Path]] = []
    per_root_vetoes: dict[Path, set[str]] = {}
    failed_db_roots: set[Path] = set()
    for root_path, has_db, _has_brain in active_roots:
        if cancel_token is not None and cancel_token.is_cancelled():
            raise OperationCancelled(cancel_token.reason or "cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            budget_cut = True
            break
        if not has_db:
            continue
        db_status: list[str] = []
        matched_rows, vetoed, db_ok = _scan_agy_ide_db_for_prior(
            root_path,
            safe_ws,
            home,
            wsl=eff_wsl,
            excl_low=excl_low,
            env=env,
            deadline=deadline,
            cancel_token=cancel_token,
            db_status_out=db_status,
        )
        eff_db_status = db_status[0] if db_status else ("ok" if db_ok else "transient_error")
        per_root_vetoes[root_path] = vetoed
        if not db_ok:
            failed_db_roots.add(root_path)
            if eff_db_status == "transient_error":
                has_transient_error = True
            elif eff_db_status == "scan_incomplete":
                budget_cut = True
                break
            continue
        for mtime, cid, tp in matched_rows:
            cid_low = cid.lower()
            if cid_low not in seen_cids:
                seen_cids.add(cid_low)
                db_cands.append((mtime, cid, tp))

    db_cands.sort(key=lambda item: item[0], reverse=True)
    for mtime, cid, tp in db_cands:
        if cancel_token is not None and cancel_token.is_cancelled():
            raise OperationCancelled(cancel_token.reason or "cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            budget_cut = True
            break
        slim, clean_cut = _load_agy_ide_prior_slim_cached(
            tp,
            cid=cid,
            safe_ws=safe_ws,
            mtime=mtime,
            max_chars=max_chars,
            wsl=eff_wsl,
            file_cache=file_cache,
            deadline=deadline,
        )
        if clean_cut:
            budget_cut = True
            break
        if slim is not None:
            parsed.append(slim)
            if len(parsed) >= max_keep:
                break

    # 2. Legacy VS Code Fork desktop brain/<cid> scan (deduplicated & never resurrecting DB-vetoed CIDs)
    raw_cands: list[tuple[float, str, Path, Path, os.stat_result, Path]] = []
    for root_path, _has_db, has_brain in active_roots:
        if budget_cut or (deadline is not None and time.monotonic() >= deadline):
            budget_cut = True
            break
        if cancel_token is not None and cancel_token.is_cancelled():
            raise OperationCancelled(cancel_token.reason or "cancelled")
        if not has_brain or root_path in failed_db_roots:
            continue
        root_vetoes = per_root_vetoes.get(root_path, set())
        real_broot = _resolve_safe_local_dir(str(root_path / "brain"), wsl=eff_wsl)
        if not real_broot:
            continue
        broot_path = Path(real_broot)
        try:
            with os.scandir(real_broot) as bit:
                for entry_idx, entry in enumerate(bit):
                    if (entry_idx & 15) == 0:
                        if cancel_token is not None and cancel_token.is_cancelled():
                            raise OperationCancelled(cancel_token.reason or "cancelled")
                        if deadline is not None and time.monotonic() >= deadline:
                            budget_cut = True
                            break
                    cid = entry.name.strip().lower()
                    if (
                        not cid
                        or cid.startswith(".")
                        or cid == excl_low
                        or cid in seen_cids
                        or cid in root_vetoes
                    ):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    cid_dir = Path(entry.path)
                    logs_dir = cid_dir / ".system_generated" / "logs"
                    tp = None
                    for cand_name in ("transcript_full.jsonl", "transcript.jsonl"):
                        cand_tp = logs_dir / cand_name
                        if not _is_path_under_dir(cand_tp, broot_path, wsl=eff_wsl):
                            continue
                        safe_tp = _safe_realpath(str(cand_tp), wsl=eff_wsl)
                        if safe_tp and os.path.isfile(safe_tp):
                            tp = Path(safe_tp)
                            break
                    if tp is None:
                        continue
                    try:
                        st = tp.stat()
                    except OSError:
                        continue
                    if st.st_size > 0 and st.st_uid == os.getuid():
                        seen_cids.add(cid)
                        raw_cands.append((st.st_mtime, cid, cid_dir, tp, st, broot_path))
        except OSError:
            continue
        if budget_cut:
            break

    raw_cands.sort(key=lambda item: item[0], reverse=True)
    inspected = 0
    legacy_added = 0
    for mtime, cid, cid_dir, tp, st, _ in raw_cands[:64]:
        if budget_cut or (deadline is not None and time.monotonic() >= deadline):
            budget_cut = True
            break
        if cancel_token is not None and cancel_token.is_cancelled():
            raise OperationCancelled(cancel_token.reason or "cancelled")
        if _is_agy_subagent(tp):
            continue
        inspected += 1
        ev = _load_agy_ide_evidence(cid_dir, tp, st, home, wsl=eff_wsl, env=env)
        if _agy_ide_evidence_matches_exact_workspace(ev, safe_ws, home, wsl=eff_wsl):
            slim, legacy_cut = _load_agy_ide_prior_slim_cached(
                tp,
                cid=cid,
                safe_ws=safe_ws,
                mtime=mtime,
                max_chars=max_chars,
                wsl=eff_wsl,
                file_cache=file_cache,
                deadline=deadline,
            )
            if legacy_cut:
                budget_cut = True
                break
            if slim is not None:
                parsed.append(slim)
                legacy_added += 1
                if legacy_added >= max_keep:
                    break
        if inspected >= 24:
            break

    parsed.sort(key=lambda item: float(item.get("jsonl_mtime") or 0.0), reverse=True)
    if status_out is not None:
        if has_transient_error:
            status_out.append("transient_error")
        elif budget_cut:
            status_out.append("scan_incomplete")
        else:
            status_out.append("complete")
    return parsed[:max_keep]
