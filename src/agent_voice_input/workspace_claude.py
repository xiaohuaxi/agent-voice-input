"""Claude Desktop (Code & Cowork) session resolution via route URL and cached metadata."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any, Mapping, Sequence
import urllib.parse

from . import _os_compat
from ._remote_probe import (
    _clean_claude_record,
    _cwd_key,
    _is_path_under_dir,
    _is_unc_or_device_path_str,
    _is_win_drive_abs_path,
    _normalize_cwd,
    encode_claude_project_dir,
)
from .app_scope import _strip_trailing_app_suffix
from .workspace_ctx import (
    SessionMatch,
    _compute_trunc_prefix,
    _effective_is_wsl,
    _is_safe_agy_cid,
    _parse_iso_timestamp,
    _resolve_safe_data_dir,
    _resolve_safe_local_dir,
    _validate_codex_local_cwd,
    is_wsl_slow_mount_path,
)


_CLAUDE_DESKTOP_REJECT_TITLES: frozenset[str] = frozenset(
    {
        "claude",
        "claude code",
        "new chat",
        "new conversation",
        "new session",
        "settings",
        "preferences",
        "welcome",
        "about",
        "search",
    }
)
_CLAUDE_DESKTOP_META_MAX_BYTES: int = 1048576  # 1 MiB safety cap
_CLAUDE_DESKTOP_ROUTE_RE = re.compile(
    r"^/(cowork|epitaxy|code)/(local_[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/?$",
    re.IGNORECASE,
)
_CLAUDE_JSONL_VALIDATE_HEAD_LINES: int = 64
_CLAUDE_JSONL_VALIDATE_MAX_LINES: int = 512
_CLAUDE_JSONL_VALIDATE_MAX_BYTES: int = 524288  # 512 KiB
_CLAUDE_META_CACHE_LOCK = threading.Lock()
_CLAUDE_META_CACHE_MAX: int = 2048


@dataclass(frozen=True)
class _ClaudeMetaSummary:
    base_dir: Path
    meta_path: Path
    meta_mtime: float
    session_id: str
    cli_session_id: str
    title: str
    started_env_id: str
    cwd: str
    fp_real: str
    fp_cwd: str
    origin_cwd: str
    user_selected_folders: Any
    resolved_folder_kinds: Any
    last_focused_ts: float
    last_activity_ts: float
    created_ts: float


_CLAUDE_META_CACHE: OrderedDict[str, tuple[int, int, _ClaudeMetaSummary | None]] = OrderedDict()


def _iter_claude_desktop_roots(
    home: Path, env: Mapping[str, str] | None = None
) -> tuple[Path, ...]:
    """Return official, 3P, and platform-specific Claude Desktop data roots."""
    return _os_compat.claude_desktop_data_roots(home, env)


def _parse_claude_desktop_page_url(page_url: str) -> tuple[str, str]:
    """Classify a sanitized Claude Desktop AXWebArea URL into ``('code'|'cowork'|'non_session'|'', local_sid)``."""
    raw = (page_url or "").strip()
    if not raw:
        return "", ""
    if len(raw) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return "non_session", ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return "non_session", ""
    scheme = parts.scheme.lower()
    netloc = (parts.netloc or "").lower()
    if not ((scheme == "app" and netloc == "localhost") or (scheme == "https" and netloc == "claude.ai")):
        return "non_session", ""
    m = _CLAUDE_DESKTOP_ROUTE_RE.match(parts.path or "")
    if not m:
        return "non_session", ""
    kind = "cowork" if m.group(1).lower() == "cowork" else "code"
    local_sid = m.group(2)
    return (kind, local_sid) if _is_safe_agy_cid(local_sid) else ("non_session", "")


def _parse_claude_desktop_window_title(window_title: str) -> tuple[str, str]:
    """Classify a Claude Desktop window title into ``('code' | 'cowork' | '', stripped_title)``."""
    raw = (window_title or "").strip()
    if not raw or len(raw) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return "", ""
    low = raw.lower()
    for admin_tag in (" [administrator]", " (admin)"):
        if low.endswith(admin_tag):
            raw = raw[: -len(admin_tag)].rstrip()
            low = raw.lower()
    if not raw or low in _CLAUDE_DESKTOP_REJECT_TITLES:
        return "", ""
    stripped_code = _strip_trailing_app_suffix(raw, ("claude code",), allow_tight_dash=True)
    if stripped_code != raw:
        if stripped_code and stripped_code.lower() not in _CLAUDE_DESKTOP_REJECT_TITLES:
            return "code", stripped_code
        return "", ""
    stripped_cowork = _strip_trailing_app_suffix(raw, ("claude",), allow_tight_dash=True)
    if stripped_cowork != raw:
        if stripped_cowork and stripped_cowork.lower() not in _CLAUDE_DESKTOP_REJECT_TITLES:
            return "cowork", stripped_cowork
        return "", ""
    return "", ""


def _iter_claude_account_dirs(
    home: Path,
    subdir_name: str,
    *,
    wsl: bool,
    env: Mapping[str, str] | None = None,
) -> tuple[list[tuple[Path, Path]], bool]:
    """Bounded 2-level enumeration of ``<root>/<subdir>/<org>/<account>`` across Claude & Claude-3p.

    Returns ``(account_dirs, had_io_error)``. Missing paths (``FileNotFoundError`` /
    ``NotADirectoryError``) are skipped cleanly, whereas real read/permission errors
    propagate ``had_io_error=True`` so callers fail closed.
    """
    out: list[tuple[Path, Path]] = []
    had_io_error = False
    for root in _iter_claude_desktop_roots(home, env):
        st_out: list[str] = []
        safe_sub = _resolve_safe_data_dir(
            root, subdir_name, wsl=wsl, check_base=True, status_out=st_out
        )
        if not safe_sub:
            if st_out and st_out[0] == "io_error":
                had_io_error = True
            continue
        base_dir = Path(safe_sub)
        org_dirs: list[Path] = []
        try:
            with os.scandir(base_dir) as org_it:
                for org_e in org_it:
                    oname = org_e.name
                    if not oname or oname.startswith(".") or oname.lower() == "skills-plugin":
                        continue
                    try:
                        org_st = org_e.stat(follow_symlinks=False)
                        if not _os_compat.is_reparse_link(org_st) and stat.S_ISDIR(org_st.st_mode):
                            org_dirs.append(Path(org_e.path))
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except OSError:
                        had_io_error = True
                        continue
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            had_io_error = True
            continue

        for org_dir in org_dirs:
            try:
                with os.scandir(org_dir) as acct_it:
                    for acct_e in acct_it:
                        aname = acct_e.name
                        if not aname or aname.startswith(".") or aname.lower() == "skills-plugin":
                            continue
                        try:
                            acct_st = acct_e.stat(follow_symlinks=False)
                            if not _os_compat.is_reparse_link(acct_st) and stat.S_ISDIR(acct_st.st_mode):
                                out.append((base_dir, Path(acct_e.path)))
                        except (FileNotFoundError, NotADirectoryError):
                            continue
                        except OSError:
                            had_io_error = True
                            continue
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                had_io_error = True
                continue
    return out, had_io_error


def _load_claude_meta_cached(
    base_dir: Path, fpath: Path, lst: os.stat_result
) -> tuple[_ClaudeMetaSummary | None, bool]:
    """Stat-keyed cache of lightweight routing fields for a Claude Desktop ``local_*.json`` file.

    Returns ``(summary, had_io_error)``. Transient ``OSError`` reads never poison the LRU cache.
    """
    cache_key = str(fpath)
    sig_mtime = lst.st_mtime_ns
    sig_size = lst.st_size
    with _CLAUDE_META_CACHE_LOCK:
        cached = _CLAUDE_META_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig_mtime and cached[1] == sig_size:
            _CLAUDE_META_CACHE.move_to_end(cache_key)
            return cached[2], False

    try:
        raw_text = fpath.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, True

    summary: _ClaudeMetaSummary | None = None
    try:
        data = json.loads(raw_text)
    except ValueError:
        data = None
    if isinstance(data, dict) and not bool(data.get("isArchived")):
        fp = data.get("folderPlace")
        fp_real = str(fp.get("realPath") or "").strip() if isinstance(fp, Mapping) else ""
        fp_cwd = str(fp.get("cwd") or "").strip() if isinstance(fp, Mapping) else ""
        summary = _ClaudeMetaSummary(
            base_dir=base_dir,
            meta_path=fpath,
            meta_mtime=float(lst.st_mtime),
            session_id=str(data.get("sessionId") or "").strip(),
            cli_session_id=str(data.get("cliSessionId") or "").strip(),
            title=str(data.get("title") or "").strip(),
            started_env_id=str(data.get("startedFromEnvironmentId") or "").strip(),
            cwd=str(data.get("cwd") or "").strip(),
            fp_real=fp_real,
            fp_cwd=fp_cwd,
            origin_cwd=str(data.get("originCwd") or "").strip(),
            user_selected_folders=data.get("userSelectedFolders"),
            resolved_folder_kinds=data.get("resolvedFolderKinds"),
            last_focused_ts=_parse_iso_timestamp(data.get("lastFocusedAt")),
            last_activity_ts=_parse_iso_timestamp(data.get("lastActivityAt")),
            created_ts=_parse_iso_timestamp(data.get("createdAt")),
        )

    with _CLAUDE_META_CACHE_LOCK:
        _CLAUDE_META_CACHE[cache_key] = (sig_mtime, sig_size, summary)
        _CLAUDE_META_CACHE.move_to_end(cache_key)
        while len(_CLAUDE_META_CACHE) > _CLAUDE_META_CACHE_MAX:
            _CLAUDE_META_CACHE.popitem(last=False)
    return summary, False


def _stat_valid_claude_meta_file(
    fpath: Path, cur_uid: int | None
) -> tuple[os.stat_result | None, bool]:
    """Return ``(stat_result, had_io_error)``; distinguishes missing paths from real I/O errors."""
    try:
        lst = os.lstat(fpath)
    except (FileNotFoundError, NotADirectoryError):
        return None, False
    except OSError:
        return None, True
    if (
        _os_compat.is_reparse_link(lst)
        or not stat.S_ISREG(lst.st_mode)
        or lst.st_size <= 0
        or lst.st_size > _CLAUDE_DESKTOP_META_MAX_BYTES
    ):
        return None, False
    if not _os_compat.is_owned_by_current_user(lst, expected_uid=cur_uid, path=fpath):
        return None, False
    return lst, False


def _find_claude_meta_by_local_id(
    home: Path,
    subdir_name: str,
    local_sid: str,
    *,
    wsl: bool,
    env: Mapping[str, str] | None = None,
) -> list[_ClaudeMetaSummary]:
    """Direct O(accounts) lookup of ``<local_sid>.json`` verifying internal ``sessionId == local_sid``."""
    if not _is_safe_agy_cid(local_sid):
        return []
    want_local_low = local_sid.strip().lower()
    cur_uid = _os_compat.current_posix_uid()
    fname = f"{local_sid}.json"
    acct_dirs, dir_io_err = _iter_claude_account_dirs(home, subdir_name, wsl=wsl, env=env)
    if dir_io_err:
        return []
    hits: list[_ClaudeMetaSummary] = []
    for base_dir, acct_dir in acct_dirs:
        fpath = acct_dir / fname
        lst, stat_io_err = _stat_valid_claude_meta_file(fpath, cur_uid)
        if stat_io_err:
            return []
        if lst is None:
            continue
        summary, io_err = _load_claude_meta_cached(base_dir, fpath, lst)
        if io_err:
            return []
        if summary is not None:
            if not summary.session_id or summary.session_id.strip().lower() != want_local_low:
                return []
            hits.append(summary)
    return hits


def _scan_claude_session_metas(
    home: Path,
    subdir_name: str,
    *,
    wsl: bool,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
) -> tuple[list[_ClaudeMetaSummary], bool]:
    """Incremental stat-cached scan of ``local_*.json`` across Claude & Claude-3p.

    Returns ``(summaries, had_io_error)``. Callers performing title disambiguation must
    fail closed when ``had_io_error`` is ``True`` so unreadable candidates cannot hide conflicts.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return [], True
    cur_uid = _os_compat.current_posix_uid()
    out: list[_ClaudeMetaSummary] = []
    scanned_bases: list[str] = []
    live_paths: set[str] = set()
    acct_dirs, had_io_error = _iter_claude_account_dirs(home, subdir_name, wsl=wsl, env=env)
    for base_dir, acct_dir in acct_dirs:
        if deadline is not None and time.monotonic() >= deadline:
            return [], True
        b_pfx = str(base_dir) + os.sep
        if b_pfx not in scanned_bases:
            scanned_bases.append(b_pfx)
        try:
            with os.scandir(acct_dir) as file_it:
                for f_e in file_it:
                    if deadline is not None and time.monotonic() >= deadline:
                        return [], True
                    fname = f_e.name
                    if not (fname.startswith("local_") and fname.endswith(".json")):
                        continue
                    fpath = Path(f_e.path)
                    lst, stat_io_err = _stat_valid_claude_meta_file(fpath, cur_uid)
                    if stat_io_err:
                        had_io_error = True
                        continue
                    if lst is None:
                        continue
                    live_paths.add(str(fpath))
                    summary, io_err = _load_claude_meta_cached(base_dir, fpath, lst)
                    if io_err:
                        had_io_error = True
                        continue
                    if summary is not None and summary.title:
                        out.append(summary)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            had_io_error = True
            continue
    if scanned_bases and not had_io_error:
        with _CLAUDE_META_CACHE_LOCK:
            stale = [
                k
                for k in _CLAUDE_META_CACHE
                if any(k.startswith(pfx) for pfx in scanned_bases) and k not in live_paths
            ]
            for k in stale:
                _CLAUDE_META_CACHE.pop(k, None)
    return out, had_io_error


def _validate_claude_desktop_jsonl(
    jsonl_path: Path, expected_cli_sid: str
) -> tuple[bool, str]:
    """Strictly verify a Claude Desktop transcript or audit JSONL carries explicit matching SID & clean dialogue.

    Enforces strict remaining-byte (512 KiB) and physical-line (512 lines, counting blank lines)
    budgets via ``readline(remaining + 1)``, inspecting at least 64 physical lines (or EOF) and
    stopping immediately without draining oversized lines when either budget is reached.
    """
    want_sid_low = (expected_cli_sid or "").strip().lower()
    resolved_sid = (expected_cli_sid or "").strip()
    saw_matching_sid = False
    saw_turn = False
    try:
        with open(jsonl_path, "rb") as f:
            phys_lines = 0
            scanned_bytes = 0
            while (
                phys_lines < _CLAUDE_JSONL_VALIDATE_MAX_LINES
                and scanned_bytes < _CLAUDE_JSONL_VALIDATE_MAX_BYTES
            ):
                remaining = _CLAUDE_JSONL_VALIDATE_MAX_BYTES - scanned_bytes
                raw = f.readline(remaining + 1)
                if not raw:
                    break
                phys_lines += 1
                scanned_bytes += len(raw)
                if len(raw) > remaining:
                    break
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if (
                    obj.get("agentId")
                    or obj.get("agent_id")
                    or obj.get("entrypoint") == "sdk-cli"
                    or bool(obj.get("isSidechain"))
                ):
                    return False, ""
                for sid_key in ("sessionId", "session_id"):
                    raw_sid = obj.get(sid_key)
                    if isinstance(raw_sid, str) and raw_sid.strip():
                        rec_sid = raw_sid.strip()
                        rec_low = rec_sid.lower()
                        if want_sid_low:
                            if rec_low != want_sid_low:
                                return False, ""
                        else:
                            want_sid_low = rec_low
                            resolved_sid = rec_sid
                        saw_matching_sid = True
                if not saw_turn and _clean_claude_record(obj) is not None:
                    saw_turn = True
                if (
                    phys_lines >= _CLAUDE_JSONL_VALIDATE_HEAD_LINES
                    and saw_matching_sid
                    and saw_turn
                ):
                    break
    except OSError:
        return False, ""
    if saw_turn and saw_matching_sid and resolved_sid:
        return True, resolved_sid
    return False, ""


def _resolve_claude_desktop_code_transcript(
    home: Path,
    cli_sid: str,
    cwd_hints: Sequence[str],
    *,
    wsl: bool,
) -> tuple[Path, os.stat_result] | None:
    if not _is_safe_agy_cid(cli_sid):
        return None
    safe_projects = _resolve_safe_data_dir(home, ".claude", "projects", wsl=wsl)
    if not safe_projects:
        return None
    projects_root = Path(safe_projects)
    cur_uid = _os_compat.current_posix_uid()
    enc_dirs: list[str] = []
    for raw_c in cwd_hints:
        if not raw_c:
            continue
        for enc in encode_claude_project_dir(raw_c, wsl=wsl):
            if enc not in enc_dirs:
                enc_dirs.append(enc)
    for enc in enc_dirs:
        enc_dir = projects_root / enc
        try:
            enc_lst = os.lstat(enc_dir)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if _os_compat.is_reparse_link(enc_lst) or not stat.S_ISDIR(enc_lst.st_mode):
            return None
        cand_tp = enc_dir / f"{cli_sid}.jsonl"
        try:
            tp_lst = os.lstat(cand_tp)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if _os_compat.is_reparse_link(tp_lst) or not stat.S_ISREG(tp_lst.st_mode) or tp_lst.st_size <= 0:
            return None
        if not _os_compat.is_owned_by_current_user(tp_lst, expected_uid=cur_uid, path=cand_tp):
            return None
        if not _is_path_under_dir(cand_tp, projects_root, wsl=wsl):
            return None
        ok, _ = _validate_claude_desktop_jsonl(cand_tp, cli_sid)
        if not ok:
            return None
        return cand_tp, tp_lst
    return None


def _extract_kind_str(val: Any) -> str:
    if isinstance(val, str):
        return val.strip().lower()
    if isinstance(val, Mapping):
        raw_k = val.get("kind")
        if isinstance(raw_k, str):
            return raw_k.strip().lower()
    return ""


def _is_non_local_uri(raw: str) -> bool:
    s = (raw or "").strip()
    if not s or "://" not in s:
        return False
    try:
        parsed = urllib.parse.urlsplit(s)
    except ValueError:
        return True
    scheme = (parsed.scheme or "").lower()
    if not scheme:
        return False
    if scheme == "file":
        netloc = (parsed.netloc or "").strip().lower()
        return bool(netloc and netloc != "localhost")
    return True


def _normalize_cowork_folder_sig(raw: str, *, wsl: bool) -> str:
    """Normalize a Cowork folder path/URI while preserving host info on non-local URIs."""
    s = (raw or "").strip()
    if not s or "\x00" in s:
        return s
    if _is_non_local_uri(s):
        try:
            parsed = urllib.parse.urlsplit(s)
        except ValueError:
            return s.rstrip("/") if len(s) > 1 else s
        scheme = (parsed.scheme or "").lower()
        netloc = parsed.netloc or ""
        if "@" in netloc:
            user_part, host_part = netloc.rsplit("@", 1)
            norm_netloc = f"{user_part}@{host_part.lower()}"
        else:
            norm_netloc = netloc.lower()
        norm_path = urllib.parse.unquote(parsed.path or "")
        if len(norm_path) > 1:
            norm_path = norm_path.rstrip("/")
        return urllib.parse.urlunsplit(
            (scheme, norm_netloc, norm_path, parsed.query, parsed.fragment)
        )
    return _normalize_cwd(s, wsl=wsl) or s


def _cowork_folder_key(raw: str, *, wsl: bool) -> str:
    """Return comparison/dedup key for a Cowork folder path/URI (case-folding Windows drive paths)."""
    sig = _normalize_cowork_folder_sig(raw, wsl=wsl)
    if not sig or _is_non_local_uri(sig):
        return sig
    return _cwd_key(sig)


def _dedup_cowork_sigs(items: Sequence[str], *, wsl: bool) -> tuple[str, ...]:
    out: list[str] = []
    seen_keys: set[str] = set()
    for raw in items:
        sig = _normalize_cowork_folder_sig(raw, wsl=wsl)
        key = _cowork_folder_key(raw, wsl=wsl)
        if key not in seen_keys:
            seen_keys.add(key)
            out.append(sig)
    return tuple(out)


def _cowork_folder_basename(raw: str, norm: str) -> str:
    target = norm or raw
    if "://" in target:
        try:
            target = urllib.parse.urlsplit(target).path or ""
        except ValueError:
            return ""
    return os.path.basename(target.rstrip("/\\"))


def _extract_cowork_folders_detailed(
    raw_folders: Any,
    raw_kinds: Any,
    *,
    home: Path,
    wsl: bool,
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], bool]:
    """Extract ``(valid_local_folders, unresolved_raw_folders, non_local_raw_folders, has_malformed)``.

    Never reads internal sandbox ``cwd``. Resolves ``resolvedFolderKinds`` by explicit path
    keys first (cross-checked against matching display entries), then unambiguous display
    matching, and uses positional indexing only for same-length pure-string lists; when
    ``resolvedFolderKinds`` is present but cannot be safely interpreted (including normalized
    path key or path/display kind conflicts), fails safe with empty local folders,
    ``has_malformed=True``, and host-preserving folder signatures for conflict disambiguation.
    """
    if raw_folders is None:
        return (), (), (), False
    if not isinstance(raw_folders, list):
        return (), (), (), True
    selected: list[str] = []
    has_malformed = False
    for item in raw_folders:
        if isinstance(item, str) and item.strip():
            selected.append(item.strip())
        else:
            has_malformed = True
    if not selected:
        return (), (), (), has_malformed

    all_raw_unresolved = _dedup_cowork_sigs(selected, wsl=wsl)
    local_selected: list[str] = []
    non_local_selected: list[str] = []

    if raw_kinds is None:
        local_selected = list(selected)
    elif isinstance(raw_kinds, Mapping):
        kind_map: dict[str, str] = {}
        for k, v in raw_kinds.items():
            if not isinstance(k, str) or not k.strip():
                return (), all_raw_unresolved, (), True
            k_str = k.strip()
            k_kind = _extract_kind_str(v)
            if not k_kind:
                return (), all_raw_unresolved, (), True
            if k_str in kind_map and kind_map[k_str] != k_kind:
                return (), all_raw_unresolved, (), True
            kind_map[k_str] = k_kind
            norm_k = _cowork_folder_key(k_str, wsl=wsl)
            if norm_k:
                if norm_k in kind_map and kind_map[norm_k] != k_kind:
                    return (), all_raw_unresolved, (), True
                kind_map[norm_k] = k_kind
        for f_str in selected:
            norm_f = _cowork_folder_key(f_str, wsl=wsl)
            exact_kind = kind_map.get(f_str, "")
            norm_kind = kind_map.get(norm_f, "") if norm_f else ""
            if exact_kind and norm_kind and exact_kind != norm_kind:
                return (), all_raw_unresolved, (), True
            kind = exact_kind or norm_kind
            if not kind:
                return (), all_raw_unresolved, (), True
            if kind == "local":
                local_selected.append(f_str)
            else:
                non_local_selected.append(f_str)
    elif isinstance(raw_kinds, list):
        if not raw_kinds:
            return (), all_raw_unresolved, (), True
        if all(isinstance(x, str) for x in raw_kinds):
            if len(raw_kinds) != len(selected) or has_malformed:
                return (), all_raw_unresolved, (), True
            for f_str, raw_k in zip(selected, raw_kinds):
                kind = raw_k.strip().lower()
                if not kind:
                    return (), all_raw_unresolved, (), True
                if kind == "local":
                    local_selected.append(f_str)
                else:
                    non_local_selected.append(f_str)
        elif all(isinstance(x, Mapping) for x in raw_kinds):
            explicit_path_map: dict[str, str] = {}
            display_map: dict[str, str] = {}
            display_folded_map: dict[str, str] = {}
            _DISPLAY_CONFLICT = "::display_conflict::"
            for item in raw_kinds:
                k_kind = _extract_kind_str(item)
                if not k_kind:
                    return (), all_raw_unresolved, (), True
                p_val = ""
                for pkey in ("path", "folderPath", "folder_path", "realPath", "uri"):
                    rv = item.get(pkey)
                    if isinstance(rv, str) and rv.strip():
                        p_val = rv.strip()
                        break
                if p_val:
                    if p_val in explicit_path_map and explicit_path_map[p_val] != k_kind:
                        return (), all_raw_unresolved, (), True
                    explicit_path_map[p_val] = k_kind
                    norm_p = _cowork_folder_key(p_val, wsl=wsl)
                    if norm_p:
                        if norm_p in explicit_path_map and explicit_path_map[norm_p] != k_kind:
                            return (), all_raw_unresolved, (), True
                        explicit_path_map[norm_p] = k_kind
                else:
                    disp = str(item.get("display") or "").strip()
                    if not disp:
                        return (), all_raw_unresolved, (), True
                    if disp in display_map and display_map[disp] != k_kind:
                        return (), all_raw_unresolved, (), True
                    display_map[disp] = k_kind
                    norm_d = _cowork_folder_key(disp, wsl=wsl)
                    if norm_d:
                        if norm_d in display_map and display_map[norm_d] != k_kind:
                            return (), all_raw_unresolved, (), True
                        display_map[norm_d] = k_kind
                    if "/" not in disp and "\\" not in disp and "://" not in disp:
                        d_low = disp.lower()
                        prev_fold = display_folded_map.get(d_low, "")
                        if prev_fold and prev_fold != k_kind:
                            display_folded_map[d_low] = _DISPLAY_CONFLICT
                        else:
                            display_folded_map[d_low] = k_kind

            def _lookup_display_bname(bname_key: str, *, is_win: bool) -> str:
                if not bname_key:
                    return ""
                return display_folded_map.get(bname_key, "") if is_win else display_map.get(bname_key, "")

            all_sigs = [_normalize_cowork_folder_sig(f, wsl=wsl) for f in selected]
            all_norms = [_cowork_folder_key(f, wsl=wsl) for f in selected]
            is_win_flags = [_is_win_drive_abs_path(sig) for sig in all_sigs]
            all_bname_keys = [
                (b.lower() if (b and is_win) else b)
                for f, sig, is_win in zip(selected, all_sigs, is_win_flags)
                for b in (_cowork_folder_basename(f, sig),)
            ]
            all_bname_ids: dict[str, set[str]] = {}
            for f_str, norm_f, bname in zip(selected, all_norms, all_bname_keys):
                if bname:
                    all_bname_ids.setdefault(bname, set()).add(norm_f or f_str)
            resolved_kinds: list[str] = [""] * len(selected)
            matched_indices: list[tuple[int, str, str, str, bool]] = []
            unmatched: list[tuple[int, str, str, str, bool]] = []
            for idx, (f_str, norm_f, bname, is_win) in enumerate(
                zip(selected, all_norms, all_bname_keys, is_win_flags)
            ):
                exact_kind = explicit_path_map.get(f_str, "")
                norm_kind = explicit_path_map.get(norm_f, "") if norm_f else ""
                if exact_kind and norm_kind and exact_kind != norm_kind:
                    return (), all_raw_unresolved, (), True
                kind = exact_kind or norm_kind
                if kind:
                    resolved_kinds[idx] = kind
                    matched_indices.append((idx, f_str, norm_f, bname, is_win))
                else:
                    unmatched.append((idx, f_str, norm_f, bname, is_win))

            # Cross-check explicit-path matches against display entries that can refer to them.
            for idx, f_str, norm_f, bname, is_win in matched_indices:
                kind = resolved_kinds[idx]
                disp_exact = display_map.get(f_str, "")
                disp_norm = display_map.get(norm_f, "") if norm_f else ""
                if disp_exact and disp_exact != kind:
                    return (), all_raw_unresolved, (), True
                if disp_norm and disp_norm != kind:
                    return (), all_raw_unresolved, (), True
                if bname and len(all_bname_ids.get(bname, ())) == 1:
                    disp_bname = _lookup_display_bname(bname, is_win=is_win)
                    if disp_bname and disp_bname != kind:
                        return (), all_raw_unresolved, (), True

            if unmatched:
                rem_bname_ids: dict[str, set[str]] = {}
                for _, f_str, norm_f, bname, _ in unmatched:
                    if bname:
                        rem_bname_ids.setdefault(bname, set()).add(norm_f or f_str)
                dup_basenames = {b for b, fids in rem_bname_ids.items() if len(fids) > 1}
                for idx, f_str, norm_f, bname, is_win in unmatched:
                    disp_exact = display_map.get(f_str, "")
                    disp_norm = display_map.get(norm_f, "") if norm_f else ""
                    if disp_exact and disp_norm and disp_exact != disp_norm:
                        return (), all_raw_unresolved, (), True
                    disp_path = disp_exact or disp_norm
                    disp_bname = (
                        _lookup_display_bname(bname, is_win=is_win)
                        if (bname and bname not in dup_basenames)
                        else ""
                    )
                    if disp_bname == _DISPLAY_CONFLICT:
                        return (), all_raw_unresolved, (), True
                    if (
                        disp_path
                        and disp_bname
                        and disp_path != disp_bname
                        and len(all_bname_ids.get(bname, ())) == 1
                    ):
                        return (), all_raw_unresolved, (), True
                    kind = disp_path or disp_bname
                    if not kind:
                        return (), all_raw_unresolved, (), True
                    resolved_kinds[idx] = kind

            resolved_kinds_by_bname: dict[tuple[str, bool], set[str]] = {}
            for bname, is_win, kind in zip(all_bname_keys, is_win_flags, resolved_kinds):
                if bname and kind:
                    resolved_kinds_by_bname.setdefault((bname, is_win), set()).add(kind)
            for (bname, is_win), rkinds in resolved_kinds_by_bname.items():
                disp_bname = _lookup_display_bname(bname, is_win=is_win)
                if disp_bname and (disp_bname == _DISPLAY_CONFLICT or disp_bname not in rkinds):
                    return (), all_raw_unresolved, (), True

            for f_str, kind in zip(selected, resolved_kinds):
                if kind == "local":
                    local_selected.append(f_str)
                else:
                    non_local_selected.append(f_str)
        else:
            return (), all_raw_unresolved, (), True
    else:
        return (), all_raw_unresolved, (), True

    valid: list[str] = []
    seen_valid_keys: set[str] = set()
    unresolved: list[str] = []
    seen_unres_keys: set[str] = set()
    for f_str in local_selected:
        safe_dir = _validate_codex_local_cwd(f_str, home=home, wsl=wsl, env=env)
        if safe_dir:
            vkey = _cwd_key(safe_dir)
            if vkey not in seen_valid_keys:
                seen_valid_keys.add(vkey)
                valid.append(safe_dir)
        else:
            norm_u = _normalize_cowork_folder_sig(f_str, wsl=wsl)
            ukey = _cowork_folder_key(f_str, wsl=wsl)
            if ukey not in seen_unres_keys:
                seen_unres_keys.add(ukey)
                unresolved.append(norm_u)
    non_local_raw = _dedup_cowork_sigs(non_local_selected, wsl=wsl)
    return tuple(valid), tuple(unresolved), non_local_raw, has_malformed


def _extract_cowork_folders(
    raw_folders: Any,
    raw_kinds: Any,
    *,
    home: Path,
    wsl: bool,
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract ``(valid_local_folders, unresolved_raw_folders)`` from Cowork metadata."""
    valid, unresolved, _, _ = _extract_cowork_folders_detailed(
        raw_folders,
        raw_kinds,
        home=home,
        wsl=wsl,
        env=env,
    )
    return valid, unresolved


def _resolve_claude_desktop_cowork_transcript(
    summary: _ClaudeMetaSummary,
    *,
    wsl: bool,
) -> tuple[Path, os.stat_result, str] | None:
    session_id_raw = summary.session_id
    raw_sid = session_id_raw[len("local_") :] if session_id_raw.startswith("local_") else session_id_raw
    if len(raw_sid) < 8 or not _is_safe_agy_cid(raw_sid):
        return None
    session_dir = summary.meta_path.parent / raw_sid[:8]
    try:
        sd_lst = os.lstat(session_dir)
    except OSError:
        return None
    if (
        _os_compat.is_reparse_link(sd_lst)
        or not stat.S_ISDIR(sd_lst.st_mode)
        or not _is_path_under_dir(session_dir, summary.base_dir, wsl=wsl)
    ):
        return None

    cur_uid = _os_compat.current_posix_uid()
    cli_sid = summary.cli_session_id
    if cli_sid:
        if not _is_safe_agy_cid(cli_sid):
            return None
        primary_dir_missing = False
        cur_dir = session_dir
        for seg in (".claude", "projects", "session"):
            cur_dir = cur_dir / seg
            try:
                seg_lst = os.lstat(cur_dir)
            except FileNotFoundError:
                primary_dir_missing = True
                break
            except OSError:
                return None
            if _os_compat.is_reparse_link(seg_lst) or not stat.S_ISDIR(seg_lst.st_mode):
                return None
        if not primary_dir_missing:
            primary_tp = cur_dir / f"{cli_sid}.jsonl"
            try:
                p_lst = os.lstat(primary_tp)
            except FileNotFoundError:
                p_lst = None
            except OSError:
                return None
            if p_lst is not None:
                if _os_compat.is_reparse_link(p_lst) or not stat.S_ISREG(p_lst.st_mode) or p_lst.st_size <= 0:
                    return None
                if not _os_compat.is_owned_by_current_user(p_lst, expected_uid=cur_uid, path=primary_tp):
                    return None
                if not _is_path_under_dir(primary_tp, summary.base_dir, wsl=wsl):
                    return None
                ok, resolved_sid = _validate_claude_desktop_jsonl(primary_tp, cli_sid)
                if not ok:
                    return None
                return primary_tp, p_lst, resolved_sid

    audit_tp = session_dir / "audit.jsonl"
    try:
        a_lst = os.lstat(audit_tp)
    except OSError:
        return None
    if _os_compat.is_reparse_link(a_lst) or not stat.S_ISREG(a_lst.st_mode) or a_lst.st_size <= 0:
        return None
    if not _os_compat.is_owned_by_current_user(a_lst, expected_uid=cur_uid, path=audit_tp):
        return None
    if not _is_path_under_dir(audit_tp, summary.base_dir, wsl=wsl):
        return None
    ok, resolved_sid = _validate_claude_desktop_jsonl(audit_tp, cli_sid)
    if not ok:
        return None
    return audit_tp, a_lst, resolved_sid


def _finalize_claude_code_candidates(
    pool: Sequence[tuple[_ClaudeMetaSummary, bool]],
    *,
    home: Path,
    wsl: bool,
    env: Mapping[str, str],
) -> SessionMatch | None:
    if not pool:
        return None
    code_cands: list[tuple[_ClaudeMetaSummary, bool, str, tuple[str, ...]]] = []
    distinct_cwds: set[str] = set()
    distinct_sids: set[str] = set()
    for summary, is_exact in pool:
        if summary.started_env_id and summary.started_env_id.lower() != "local":
            return None
        safe_cwd = ""
        for cand_c in (summary.cwd, summary.fp_real, summary.fp_cwd):
            if cand_c:
                safe_cwd = _validate_codex_local_cwd(cand_c, home=home, wsl=wsl, env=env)
                if safe_cwd:
                    break
        if not safe_cwd or not summary.cli_session_id:
            return None
        distinct_cwds.add(_cwd_key(safe_cwd))
        distinct_sids.add(summary.cli_session_id.lower())
        code_cands.append(
            (summary, is_exact, safe_cwd, (summary.cwd, summary.fp_real, summary.fp_cwd, safe_cwd, summary.origin_cwd))
        )
    # Fail closed if candidates span multiple repos OR multiple distinct active session IDs (e.g. Claude + Claude-3p).
    if len(distinct_cwds) != 1 or len(distinct_sids) != 1:
        return None

    chosen_summary, _, safe_cwd, cwd_hints = max(
        code_cands,
        key=lambda item: (
            1 if item[1] else 0,
            item[0].last_focused_ts,
            item[0].last_activity_ts,
            item[0].created_ts,
            item[0].meta_mtime,
        ),
    )
    resolved_code = _resolve_claude_desktop_code_transcript(
        home, chosen_summary.cli_session_id, cwd_hints, wsl=wsl
    )
    if resolved_code is None:
        return None
    tp_path, tp_stat = resolved_code
    return SessionMatch(
        cli="claude",
        session_id=chosen_summary.cli_session_id,
        jsonl_path=str(tp_path),
        cwd=safe_cwd,
        matched_by="claude_desktop_code",
        jsonl_mtime=tp_stat.st_mtime,
    )


def _finalize_claude_cowork_candidates(
    pool: Sequence[tuple[_ClaudeMetaSummary, bool]],
    *,
    home: Path,
    wsl: bool,
    env: Mapping[str, str],
) -> SessionMatch | None:
    if not pool:
        return None
    cowork_cands: list[
        tuple[
            _ClaudeMetaSummary,
            bool,
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
            bool,
        ]
    ] = []
    present_cli_sids: set[str] = set()
    has_missing_cli_sid = False
    distinct_folder_sigs: set[
        tuple[frozenset[str], frozenset[str], frozenset[str], bool]
    ] = set()
    for summary, is_exact in pool:
        valid_folders, unresolved_raw, non_local_raw, has_malformed = (
            _extract_cowork_folders_detailed(
                summary.user_selected_folders,
                summary.resolved_folder_kinds,
                home=home,
                wsl=wsl,
                env=env,
            )
        )
        cli_sid = summary.cli_session_id.strip()
        if cli_sid:
            present_cli_sids.add(cli_sid.lower())
        else:
            if not summary.session_id.strip():
                return None
            has_missing_cli_sid = True
        distinct_folder_sigs.add(
            (
                frozenset(_cwd_key(f) for f in valid_folders),
                frozenset(_cowork_folder_key(f, wsl=wsl) for f in unresolved_raw),
                frozenset(_cowork_folder_key(f, wsl=wsl) for f in non_local_raw),
                has_malformed,
            )
        )
        cowork_cands.append(
            (
                summary,
                is_exact,
                valid_folders,
                unresolved_raw,
                non_local_raw,
                has_malformed,
            )
        )
    if len(distinct_folder_sigs) != 1 or len(present_cli_sids) > 1:
        return None

    chosen_idx = max(
        range(len(cowork_cands)),
        key=lambda i: (
            1 if cowork_cands[i][1] else 0,
            cowork_cands[i][0].last_activity_ts,
            cowork_cands[i][0].created_ts,
            cowork_cands[i][0].meta_mtime,
        ),
    )
    (
        chosen_summary,
        _,
        chosen_folders,
        chosen_unresolved,
        chosen_non_local,
        chosen_has_malformed,
    ) = cowork_cands[chosen_idx]
    if len(cowork_cands) > 1 and has_missing_cli_sid:
        resolved_all: list[tuple[Path, os.stat_result, str]] = []
        actual_sids: set[str] = set()
        for item in cowork_cands:
            res = _resolve_claude_desktop_cowork_transcript(item[0], wsl=wsl)
            if res is None:
                return None
            eff_s = res[2].strip().lower()
            if not eff_s:
                return None
            actual_sids.add(eff_s)
            resolved_all.append(res)
        if len(actual_sids) != 1:
            return None
        resolved_cowork = resolved_all[chosen_idx]
    else:
        resolved_cowork = _resolve_claude_desktop_cowork_transcript(chosen_summary, wsl=wsl)
        if resolved_cowork is None:
            return None
    tp_path, tp_stat, eff_sid = resolved_cowork
    sandbox_roots: list[Path] = []
    seen_sroots: set[Path] = set()
    for item in cowork_cands:
        if item[0].base_dir not in seen_sroots:
            seen_sroots.add(item[0].base_dir)
            sandbox_roots.append(item[0].base_dir)
    for root in _iter_claude_desktop_roots(home, env):
        safe_sroot = _resolve_safe_data_dir(
            root, "local-agent-mode-sessions", wsl=wsl, check_base=True
        )
        if safe_sroot:
            sp = Path(safe_sroot)
            if sp not in seen_sroots:
                seen_sroots.add(sp)
                sandbox_roots.append(sp)
    in_sandbox = bool(
        len(chosen_folders) == 1
        and any(
            _is_path_under_dir(Path(chosen_folders[0]), sroot, wsl=wsl)
            for sroot in sandbox_roots
        )
    )
    eff_cwd = (
        chosen_folders[0]
        if (
            len(chosen_folders) == 1
            and not chosen_unresolved
            and not chosen_has_malformed
            and not in_sandbox
        )
        else ""
    )
    cold_start_prior_eligible = bool(eff_cwd) and not chosen_non_local
    return SessionMatch(
        cli="claude",
        session_id=eff_sid,
        jsonl_path=str(tp_path),
        cwd=eff_cwd,
        matched_by="claude_desktop_cowork",
        jsonl_mtime=tp_stat.st_mtime,
        cold_start_prior_eligible=cold_start_prior_eligible,
    )


def resolve_claude_desktop_session_by_title(
    window_title: str,
    *,
    page_url: str = "",
    home: Path | None = None,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
) -> SessionMatch | None:
    """Resolve a Claude Desktop Code or Cowork session via exact AXWebArea route URL or Code-title fallback.

    Primary path uses ``page_url`` (``app://localhost/cowork/local_<uuid>`` or
    ``app://localhost/epitaxy/local_<uuid>``) to directly pinpoint the session metadata file,
    failing closed on cloud/blank routes (``/new``, ``/chat/...``, ``/epitaxy`` without ID).
    When ``page_url`` is absent, only ``" - Claude Code"`` titles fall back to incremental
    stat-cached scanning (failing closed on multi-SID ties), while bare ``" - Claude"`` titles
    fail closed to prevent cloud Chat from matching same-titled Cowork sessions.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return None
    eff_env = os.environ if env is None else env
    eff_home = home if home is not None else Path(_os_compat.resolve_env_home(eff_env) or Path.home())
    eff_wsl = _effective_is_wsl(wsl, env)

    route_kind, route_local_sid = _parse_claude_desktop_page_url(page_url)
    if route_kind == "non_session":
        return None
    if route_kind == "code":
        hits = _find_claude_meta_by_local_id(
            eff_home, "claude-code-sessions", route_local_sid, wsl=eff_wsl, env=eff_env
        )
        if deadline is not None and time.monotonic() >= deadline:
            return None
        return _finalize_claude_code_candidates(
            [(h, True) for h in hits], home=eff_home, wsl=eff_wsl, env=eff_env
        )
    if route_kind == "cowork":
        hits = _find_claude_meta_by_local_id(
            eff_home, "local-agent-mode-sessions", route_local_sid, wsl=eff_wsl, env=eff_env
        )
        if deadline is not None and time.monotonic() >= deadline:
            return None
        return _finalize_claude_cowork_candidates(
            [(h, True) for h in hits], home=eff_home, wsl=eff_wsl, env=eff_env
        )

    # No page_url available: only " - Claude Code" may fall back to title scanning;
    # " - Claude" without a /cowork/local_<uuid> route cannot distinguish Chat from Cowork -> fail closed.
    mode_kind, stripped_title = _parse_claude_desktop_window_title(window_title)
    if mode_kind != "code" or not stripped_title:
        return None
    summaries, had_io_error = _scan_claude_session_metas(
        eff_home, "claude-code-sessions", wsl=eff_wsl, env=eff_env, deadline=deadline
    )
    if had_io_error or not summaries or (deadline is not None and time.monotonic() >= deadline):
        return None

    trunc_prefix = _compute_trunc_prefix(stripped_title)
    is_truncated = stripped_title.endswith("...") or stripped_title.endswith("\u2026")
    pool: list[tuple[_ClaudeMetaSummary, bool]] = []
    for summary in summaries:
        is_exact = summary.title == stripped_title
        is_prefix = (
            not is_exact
            and bool(trunc_prefix)
            and summary.title.startswith(trunc_prefix)
            and len(summary.title) > len(trunc_prefix)
        )
        if is_exact or is_prefix:
            pool.append((summary, is_exact))
    if not pool:
        return None

    if not is_truncated:
        exact_only = [item for item in pool if item[1]]
        if exact_only:
            pool = exact_only
    return _finalize_claude_code_candidates(pool, home=eff_home, wsl=eff_wsl, env=eff_env)
