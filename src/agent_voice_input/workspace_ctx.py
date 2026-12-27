"""Workspace Git status, core/shallow file scanning, hotword extraction, and shared desktop helpers."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Iterable, Iterator, Mapping, Sequence
import unicodedata
import urllib.parse

from . import _os_compat
from .cancel import CancelToken, OperationCancelled, remaining, step_timeout

from ._remote_probe import (
    READONLY_SQLITE_TIMEOUT_SEC,
    S1_MAX_FILES,
    S1_MAX_SKILLS,
    STAGE1_WORKSPACE_FILES_LIMIT,
    _SHALLOW_DOC_AND_CODE_EXTS,
    _SHALLOW_SKIP_BASES_LOW,
    _SHALLOW_SKIP_DIRS_LOW,
    _TECH_IDENT_RE,
    _decode_nul_git_paths,
    _file_stems_for_hotwords_pure,
    _is_broad_or_unsafe_workspace_dir,
    _is_unc_or_device_path_str,
    _is_win_drive_abs_path,
    _is_wsl_slow_mount_str,
    _keep_tech_token,
    _normalize_cwd,
    _safe_realpath,
    _scan_local_skill_names_dir,
    _strip_file_uri_drive_slash,
    select_repo_structure_from_git,
)
from .app_scope import (
    is_remote_ide_window,
    parse_ide_window_title,
)


@dataclass(frozen=True)
class SessionMatch:
    cli: str  # "codex" | "claude" | "agy" | "grokbot" | "workspace" | "remote"
    session_id: str
    jsonl_path: str
    cwd: str = ""
    matched_by: str = ""  # "registry" | "title_uuid" | "title_prefix" | "tmux_registry" | "tmux_pane_title" | "tmux_proc_scan" | "tty_registry" | "tty_ps" | "proc_scan" | "recent_root" | "ide_brain" | "ide_db_title" | "codex_desktop_db" | "claude_desktop_code" | "claude_desktop_cowork" | "grokbot_selection" | "remote_*"
    pts_mtime: float = 0.0
    jsonl_mtime: float = 0.0
    thread_name: str = ""
    origin: str = "local"
    host_name: str = ""
    remote_title: str = ""
    account_scope: str = ""
    cold_start_prior_eligible: bool = True

    @property
    def session_key(self) -> str:
        if self.origin == "remote" and self.host_name:
            return f"remote:{self.host_name}:{self.cli}:{self.session_id}"
        return f"{self.cli}:{self.session_id}"

    @property
    def state_key(self) -> str:
        """Internal tracker/refiner cache key scoped by opaque ``account_scope`` when set."""
        if self.account_scope:
            return f"{self.session_key}@{self.account_scope}"
        return self.session_key


GROKBOT_MATCHED_BY = "grokbot_selection"

KNOWN_MATCHED_BY: frozenset[str] = frozenset(
    {
        "registry",
        "title_uuid",
        "title_prefix",
        "tty_registry",
        "tty_ps",
        "proc_scan",
        "recent_root",
        "tmux",
        "tmux_pane",
        "tmux_registry",
        "tmux_pane_title",
        "tmux_proc_scan",
        "ide_brain",
        "ide_db_title",
        "codex_desktop_db",
        "claude_desktop_code",
        "claude_desktop_cowork",
        GROKBOT_MATCHED_BY,
        "explicit",
        "remote",
        "remote_ssh",
        "remote_cache",
        "remote_whitelist",
        "remote_proc",
        "remote_registry",
        "remote_title_token",
        "remote_cwd",
        "remote_cwd_only",
        "remote_tmux_title",
        "remote_tmux_proc",
    }
)


def sanitize_matched_by_value(
    raw: Any,
    *,
    is_remote: bool = False,
    fallback_unknown: bool = True,
) -> str:
    """Validate ``matched_by`` against the closed ``KNOWN_MATCHED_BY`` allowlist.

    When ``fallback_unknown`` is True (live pipeline/snapshot emission), unknown non-empty
    values collapse to ``"remote"`` or ``"other"``. When False (historical diag record
    reading), only ``KNOWN_MATCHED_BY | {"other"}`` pass and unknown values clear to ``""``.
    """
    val = str(raw or "").strip()
    if not val:
        return ""
    if val in KNOWN_MATCHED_BY:
        return val
    if not fallback_unknown:
        return "other" if val == "other" else ""
    return "remote" if is_remote else "other"


# ---------------------------------------------------------------------------
# Git status & technical identifier hotword extraction
# ---------------------------------------------------------------------------

BUILTIN_AGENT_HOTWORDS: tuple[str, ...] = (
    # Priority 1: Coding Agents & IDEs (kept first so low-quota ASR providers capture them first)
    "Claude Code", "Codex", "Antigravity", "agy", "Cursor", "Windsurf",
    "Aider", "OpenCode", "Gemini CLI", "VS Code", "JetBrains", "Copilot",
    # Priority 2: Model families & common API providers
    "Claude", "Opus", "Sonnet", "Haiku", "GPT", "OpenAI", "Gemini", "Flash",
    "Qwen", "DeepSeek", "Kimi", "Whisper", "Groq", "OpenRouter", "DashScope",
    "Ollama", "豆包",
    # Priority 3: Agent engineering & terminal workflow terms
    "subagent", "MCP", "SKILL.md", "AGENTS.md", "CLAUDE.md", "worktree",
    "tmux", "Ghostty", "WSL2", "SSH", "CLI", "hotkey",
    # Priority 4: Common software engineering terms
    "GitHub", "Git", "rebase", "cherry-pick", "PR", "CI/CD",
    "Docker", "Kubernetes", "Python", "TypeScript", "Rust", "Go",
    "React", "Next.js", "Tailwind", "API", "REST", "GraphQL",
    "OAuth", "JWT", "JSON", "JSONL", "YAML", "TOML",
    "SQL", "PostgreSQL", "Redis", "pytest", "ffmpeg", "regex",
    "async", "webhook", "stdout", "stderr", "README",
)

_CJK_HOTWORD_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_BUILTIN_AGENT_HOTWORDS_NON_CJK: tuple[str, ...] = tuple(
    w for w in BUILTIN_AGENT_HOTWORDS if not _CJK_HOTWORD_RE.search(w)
)


def get_builtin_agent_hotwords(language: str = "auto") -> tuple[str, ...]:
    """Return built-in agent hotwords, dropping CJK entries for explicit non-Chinese languages."""
    raw = (language or "auto").strip().lower()
    if not raw or raw == "auto" or raw == "zh" or raw.startswith(("zh-", "zh_", "zh.", "zh@")):
        return BUILTIN_AGENT_HOTWORDS
    return _BUILTIN_AGENT_HOTWORDS_NON_CJK

REPO_FILES_CACHE_TTL_SEC: float = 300.0


def _dedupe_hotwords_ci(words: Sequence[str]) -> list[str]:
    # Intentional local mirror of hotwords.normalize_hotword_key: workspace_ctx is imported
    # on the lightweight session-hook fast path, which must not load agent_voice_input.hotwords.
    out: list[str] = []
    seen_low: set[str] = set()
    for raw in words:
        w = raw.strip()
        if w and (low := unicodedata.normalize("NFC", w).strip().lower()) not in seen_low:
            seen_low.add(low)
            out.append(w)
    return out


def _detect_host_is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in os.uname().release.lower()
    except (AttributeError, OSError):
        return False


_HOST_IS_WSL: bool = _detect_host_is_wsl()


def _effective_is_wsl(wsl: bool | None = None, env: Mapping[str, str] | None = None) -> bool:
    if wsl is not None:
        return bool(wsl)
    if not _os_compat.is_wsl_or_posix_host():
        return False
    src = env if env is not None else os.environ
    return _HOST_IS_WSL or bool((src.get("WSL_DISTRO_NAME") or "").strip() or (src.get("WSL_INTEROP") or "").strip())


def is_wsl_slow_mount_path(
    path_str: str, *, wsl: bool | None = None, env: Mapping[str, str] | None = None
) -> bool:
    """Pure-string zero-I/O check blocking WSL2 ``/mnt/`` DrvFS and UNC mounts."""
    if not _effective_is_wsl(wsl, env):
        return False
    return _is_wsl_slow_mount_str(path_str)


def _resolve_safe_local_dir(path_str: str, *, wsl: bool) -> str:
    """Validate directory without touching ``/mnt/`` before, during, or after symlink resolution."""
    real = _safe_realpath(path_str, wsl=wsl)
    if not real:
        return ""
    try:
        return real if os.path.isdir(real) else ""
    except OSError:
        return ""


def _resolve_safe_data_dir(
    base: Path,
    *parts: str,
    wsl: bool,
    check_base: bool = False,
    status_out: list[str] | None = None,
) -> str:
    """Resolve a controlled desktop data directory step-by-step, verifying each segment is non-UNC and non-reparse before descending."""
    def _fail(status: str) -> str:
        if status_out is not None:
            status_out.append(status)
        return ""

    base_str = str(base)
    if (
        not base_str
        or "\x00" in base_str
        or _is_unc_or_device_path_str(base_str)
        or is_wsl_slow_mount_path(base_str, wsl=wsl)
    ):
        return _fail("rejected")

    is_posix = _os_compat.is_wsl_or_posix_host()

    def _check_dir(target: Path) -> str:
        t_str = str(target)
        if _is_unc_or_device_path_str(t_str) or is_wsl_slow_mount_path(t_str, wsl=wsl):
            return "rejected"
        try:
            lst = os.lstat(target)
        except (FileNotFoundError, NotADirectoryError):
            return "missing"
        except OSError:
            return "io_error"
        if not is_posix or int(getattr(lst, "st_reparse_tag", 0) or 0) != 0 or (
            int(getattr(lst, "st_file_attributes", 0) or 0) & 0x0400
        ):
            if _os_compat.is_reparse_link(lst) or not stat.S_ISDIR(lst.st_mode) or int(getattr(lst, "st_reparse_tag", 0) or 0) != 0 or (
                int(getattr(lst, "st_file_attributes", 0) or 0) & 0x0400
            ):
                return "rejected"
            return "ok"
        if stat.S_ISLNK(lst.st_mode):
            if not _safe_realpath(t_str, wsl=wsl):
                return "rejected"
            try:
                st = os.stat(target)
            except (FileNotFoundError, NotADirectoryError):
                return "rejected"
            except OSError:
                return "io_error"
            return "ok" if stat.S_ISDIR(st.st_mode) else "rejected"
        return "ok" if stat.S_ISDIR(lst.st_mode) else "rejected"

    if check_base or not parts:
        base_st = _check_dir(base)
        if base_st != "ok":
            return _fail(base_st)

    cur = base
    for part in parts:
        if (
            not part
            or part in (".", "..")
            or "\x00" in part
            or "/" in part
            or "\\" in part
        ):
            return _fail("rejected")
        cur = cur / part
        seg_st = _check_dir(cur)
        if seg_st != "ok":
            return _fail(seg_st)

    resolved = _resolve_safe_local_dir(str(cur), wsl=wsl)
    if not resolved:
        return _fail("rejected")
    if status_out is not None:
        status_out.append("ok")
    return resolved


def _has_git_marker(dir_path: str) -> bool:
    try:
        return bool(dir_path) and os.path.exists(os.path.join(dir_path, ".git"))
    except OSError:
        return False


def _is_inside_git_worktree(
    dir_path: str, *, home: Path | None = None, max_depth: int = 12, wsl: bool = False
) -> bool:
    cur = _normalize_cwd(dir_path)
    for _ in range(max_depth + 1):
        if not cur or _is_broad_or_unsafe_workspace_dir(cur, home, wsl=wsl):
            return False
        if _has_git_marker(cur):
            return True
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            return False
        cur = parent
    return False


def _file_stems_for_hotwords(
    filenames: Sequence[str], *, limit: int = STAGE1_WORKSPACE_FILES_LIMIT
) -> list[str]:
    return _file_stems_for_hotwords_pure(filenames, limit=limit)


def read_workspace_shallow_files(
    cwd: str,
    *,
    home: Path | None = None,
    max_files: int = 20,
    max_entries: int = 200,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Bounded ``os.scandir`` fallback (root + 1 subdir level) for non-Git folders."""
    eff_wsl = _effective_is_wsl(wsl, env)
    eff_env = os.environ if env is None else env
    eff_home = home if home is not None else Path(_os_compat.resolve_env_home(eff_env) or Path.home())
    if _is_broad_or_unsafe_workspace_dir(cwd, eff_home, wsl=eff_wsl):
        return []
    real_cwd = _resolve_safe_local_dir(cwd, wsl=eff_wsl)
    if (
        not real_cwd
        or _is_broad_or_unsafe_workspace_dir(real_cwd, eff_home, wsl=eff_wsl)
        or _is_inside_git_worktree(real_cwd, home=eff_home, wsl=eff_wsl)
    ):
        return []

    scanned = 0

    def _accept_file_name(name: str) -> bool:
        if not name or name.startswith((".", "~$")) or name.lower() in _SHALLOW_SKIP_BASES_LOW:
            return False
        stem, ext = os.path.splitext(name)
        return ext.lower() in _SHALLOW_DOC_AND_CODE_EXTS and 2 <= len(stem.strip()) <= 64

    def _scan_dir(dir_path: str, *, include_dirs: bool) -> tuple[list[str], list[str]]:
        nonlocal scanned
        files: list[str] = []
        dirs: list[str] = []
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    if scanned >= max_entries:
                        break
                    scanned += 1
                    ename = entry.name
                    if not ename or ename.startswith((".", "~$")):
                        continue
                    try:
                        if include_dirs and entry.is_dir(follow_symlinks=False):
                            if ename.lower() not in _SHALLOW_SKIP_DIRS_LOW:
                                dirs.append(entry.path)
                        elif entry.is_file(follow_symlinks=False) and _accept_file_name(ename):
                            files.append(ename)
                    except OSError:
                        continue
        except OSError:
            return [], []
        files.sort(key=str.lower)
        dirs.sort(key=lambda p: os.path.basename(p).lower())
        return files, dirs

    root_files, sub_dirs = _scan_dir(real_cwd, include_dirs=True)
    sub_files: list[str] = []
    for sdir in sub_dirs:
        if scanned >= max_entries or len(root_files) + len(sub_files) >= max_files * 2:
            break
        lvl_files, _ = _scan_dir(sdir, include_dirs=False)
        sub_files.extend(lvl_files)

    out: list[str] = []
    seen_low: set[str] = set()
    for fname in (*root_files, *sub_files):
        if (low := fname.lower()) not in seen_low:
            seen_low.add(low)
            out.append(fname)
            if len(out) >= max_files:
                break
    return out


_IDE_SEARCH_SUBDIRS: tuple[str, ...] = (
    "repos", "projects", "code", "work", "dev", "src", "github", "workspace", "Developer", "Documents", "Desktop",
)
_IDE_HOME_SKIP_NAMES: frozenset[str] = frozenset({
    "library", ".cache", ".local", ".ssh", ".gnupg", ".npm", ".cargo", ".gemini", ".claude", ".codex",
})


def _expand_home_prefix(raw_path: str, home: Path) -> str:
    s = raw_path.strip()
    if s == "~":
        return str(home)
    if s.startswith(("~/", "~\\")):
        return str(home / s[2:].replace("\\", "/"))
    return s


def _collect_bounded_ancestors(start_path: str, *, home: Path, wsl: bool, max_levels: int = 12) -> list[str]:
    real = _safe_realpath(start_path, wsl=wsl)
    if not real:
        return []
    cur = _normalize_cwd(real if os.path.isdir(real) else os.path.dirname(real))
    ancestors: list[str] = []
    for _ in range(max_levels + 1):
        if not cur or _is_broad_or_unsafe_workspace_dir(cur, home, wsl=wsl):
            break
        if os.path.isdir(cur):
            ancestors.append(cur)
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = _normalize_cwd(parent)
    return ancestors


def _pick_unique_workspace_dir(candidates: Iterable[str], *, home: Path, wsl: bool) -> str:
    """Deduplicate by ``(st_dev, st_ino)``; accept unique dir, prefer sole ``.git`` on ties, or return ``''``."""
    unique_items: list[tuple[str, bool]] = []
    seen_inodes: set[tuple[int, int]] = set()
    for raw in candidates:
        safe_dir = _resolve_safe_local_dir(raw, wsl=wsl)
        if not safe_dir or _is_broad_or_unsafe_workspace_dir(safe_dir, home, wsl=wsl):
            continue
        try:
            st = os.stat(safe_dir)
        except OSError:
            continue
        fid = (st.st_dev, st.st_ino)
        if fid not in seen_inodes:
            seen_inodes.add(fid)
            unique_items.append((safe_dir, _has_git_marker(safe_dir)))
    if len(unique_items) == 1:
        return unique_items[0][0]
    git_dirs = [p for p, has_git in unique_items if has_git]
    return git_dirs[0] if len(git_dirs) == 1 else ""


def resolve_ide_workspace_cwd(
    win: Any,
    *,
    home: Path,
    known_cwds: Iterable[str] = (),
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve local IDE workspace directory (Git repo or ordinary folder) without directory recursion."""
    if is_remote_ide_window(win):
        return ""
    eff_wsl = _effective_is_wsl(wsl, env)
    title_info = parse_ide_window_title(win)
    if title_info is not None and (
        title_info.remote_kind == "remote"
        or (title_info.remote_kind == "wsl" and not eff_wsl)
    ):
        return ""

    root_name = title_info.root_name.strip() if title_info is not None else ""
    if root_name in (".", "..") or any(ch in root_name for ch in ("/", "\\", "\x00")):
        root_name = ""
    want_low = root_name.lower()

    # 1. macOS AXDocument file:// URL (and fail-closed on UNC/device paths or non-WSL vscode-remote://)
    raw_doc = (getattr(win, "document", "") or "").strip()
    if raw_doc:
        if raw_doc.lower().startswith("vscode-remote://") and not eff_wsl:
            return ""
        if _is_unc_or_device_path_str(raw_doc):
            return ""
    if raw_doc.lower().startswith("file://") and not is_wsl_slow_mount_path(raw_doc, wsl=eff_wsl):
        try:
            parsed_doc = urllib.parse.urlsplit(raw_doc)
        except ValueError:
            parsed_doc = None
        if parsed_doc is not None and (not parsed_doc.netloc or parsed_doc.netloc.lower() == "localhost"):
            raw_doc_path = urllib.parse.unquote(parsed_doc.path or "")
            if _is_unc_or_device_path_str(raw_doc_path):
                return ""
            doc_path = _strip_file_uri_drive_slash(raw_doc_path)
            if not is_wsl_slow_mount_path(doc_path, wsl=eff_wsl):
                ancestors = _collect_bounded_ancestors(doc_path, home=home, wsl=eff_wsl)
                if want_low:
                    if hit := next((a for a in ancestors if os.path.basename(a).lower() == want_low), ""):
                        return hit
                    # External document outside named workspace (e.g. ~/.zshrc): ignore document and fall through.
                elif hit := next((a for a in ancestors if _has_git_marker(a)), ""):
                    return hit

    # 2. Explicit path in IDE title (e.g. JetBrains [~/repos/proj] or Sublime ~/repos/proj/a.py):
    # authoritative for that window — never fall back to guessing same-named local folders if invalid/slow-mount.
    if title_info is not None and title_info.explicit_path:
        exp_expanded = _expand_home_prefix(title_info.explicit_path, home)
        if _is_unc_or_device_path_str(exp_expanded) or is_wsl_slow_mount_path(exp_expanded, wsl=eff_wsl):
            return ""
        exp_dir = _resolve_safe_local_dir(exp_expanded, wsl=eff_wsl)
        if exp_dir and not _is_broad_or_unsafe_workspace_dir(exp_dir, home, wsl=eff_wsl) and _has_git_marker(exp_dir):
            return exp_dir
        ancs = _collect_bounded_ancestors(exp_dir or exp_expanded, home=home, wsl=eff_wsl)
        if want_low and (hit := next((a for a in ancs if os.path.basename(a).lower() == want_low), "")):
            return hit
        if hit := next((a for a in ancs if _has_git_marker(a)), ""):
            return hit
        return exp_dir if (exp_dir and not _is_broad_or_unsafe_workspace_dir(exp_dir, home, wsl=eff_wsl)) else ""

    if not want_low:
        return ""

    # 3. Combine known active session CWDs and fixed 1-level candidate roots under unified inode/conflict rules.
    probe_cands = [
        c for c in known_cwds
        if c
        and not _is_unc_or_device_path_str(c)
        and not is_wsl_slow_mount_path(c, wsl=eff_wsl)
        and os.path.basename(c.rstrip("/\\")).lower() == want_low
    ]
    probe_cands.extend(str(home / sub / root_name) for sub in _IDE_SEARCH_SUBDIRS)
    if want_low not in _IDE_HOME_SKIP_NAMES:
        probe_cands.append(str(home / root_name))
    return _pick_unique_workspace_dir(probe_cands, home=home, wsl=eff_wsl)

def _decode_vscode_remote_wsl_path(
    parts: urllib.parse.SplitResult,
    *,
    wsl: bool,
    env: Mapping[str, str] | None = None,
) -> str:
    """Decode ``vscode-remote://wsl+<distro>/...`` (including ``wsl%2B``) only on a matching WSL host."""
    if not wsl:
        return ""
    authority = urllib.parse.unquote(parts.netloc or "")
    if not authority.lower().startswith("wsl+"):
        return ""
    uri_distro = authority[4:].strip()
    src_env = os.environ if env is None else env
    cur_distro = (src_env.get("WSL_DISTRO_NAME") or "").strip()
    if cur_distro and (not uri_distro or uri_distro.lower() != cur_distro.lower()):
        return ""
    return urllib.parse.unquote(parts.path or "")

_ISO_FRAC_RE = re.compile(r"(\.\d{6})\d+")
_NUM_TS_RE = re.compile(r"^\d+(?:\.\d+)?$")

def _is_safe_agy_cid(cid: str) -> bool:
    s = (cid or "").strip()
    return bool(
        s
        and not s.startswith(".")
        and ".." not in s
        and not any(ch in s for ch in ("/", "\\", "\x00"))
    )


def _parse_iso_timestamp(raw: Any) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val / 1000.0 if val > 1e12 else (val if val > 0.0 else 0.0)
    s = str(raw or "").strip()
    if not s:
        return 0.0
    if _NUM_TS_RE.match(s):
        val = float(s)
        return val / 1000.0 if val > 1e12 else (val if val > 0.0 else 0.0)
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    s = _ISO_FRAC_RE.sub(r"\1", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, dt.timestamp())


def _compute_trunc_prefix(win_title: str) -> str:
    if win_title.endswith("..."):
        cand_pfx = win_title[:-3]
    elif win_title.endswith("\u2026"):
        cand_pfx = win_title[:-1]
    else:
        return ""
    pfx_s = cand_pfx.strip()
    min_pfx = 4 if _CJK_HOTWORD_RE.search(pfx_s) else 8
    return cand_pfx if len(pfx_s) >= min_pfx else ""

def _open_readonly_sqlite(
    db_path: Path,
    *,
    wsl: bool,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
    raise_on_error: bool = False,
) -> sqlite3.Connection | None:
    """Open a regular local SQLite DB read-only without ``immutable=1`` (WAL-safe, rejects symlinks).

    Clamps lock-wait ``timeout`` to ``min(READONLY_SQLITE_TIMEOUT_SEC, rem)`` and short-circuits
    when ``cancel_token`` is already cancelled or ``deadline`` has already expired.
    """
    if cancel_token is not None and cancel_token.is_cancelled():
        if raise_on_error:
            raise OperationCancelled(cancel_token.reason or "cancelled")
        return None
    rem = remaining(deadline)
    if rem is not None and rem <= 0.0:
        if raise_on_error:
            raise TimeoutError("readonly sqlite deadline exceeded")
        return None
    db_str = str(db_path)
    parent_str = str(db_path.parent)
    if (
        _is_unc_or_device_path_str(db_str)
        or _is_unc_or_device_path_str(parent_str)
        or is_wsl_slow_mount_path(db_str, wsl=wsl)
        or is_wsl_slow_mount_path(parent_str, wsl=wsl)
    ):
        return None
    is_posix = _os_compat.is_wsl_or_posix_host()
    try:
        parent_lst = os.lstat(db_path.parent)
    except OSError:
        return None
    if not is_posix or int(getattr(parent_lst, "st_reparse_tag", 0) or 0) != 0 or (
        int(getattr(parent_lst, "st_file_attributes", 0) or 0) & 0x0400
    ):
        if _os_compat.is_reparse_link(parent_lst) or not stat.S_ISDIR(parent_lst.st_mode) or int(getattr(parent_lst, "st_reparse_tag", 0) or 0) != 0 or (
            int(getattr(parent_lst, "st_file_attributes", 0) or 0) & 0x0400
        ):
            return None
    elif stat.S_ISLNK(parent_lst.st_mode):
        if not _safe_realpath(parent_str, wsl=wsl):
            return None
        try:
            parent_st = os.stat(db_path.parent)
        except OSError:
            return None
        if not stat.S_ISDIR(parent_st.st_mode):
            return None
    elif not stat.S_ISDIR(parent_lst.st_mode):
        return None
    try:
        lst = os.lstat(db_path)
    except OSError:
        return None
    if _os_compat.is_reparse_link(lst) or not stat.S_ISREG(lst.st_mode):
        return None
    for sidecar_suffix in ("-wal", "-shm"):
        sidecar_path = f"{db_path}{sidecar_suffix}"
        try:
            sc_lst = os.lstat(sidecar_path)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if _os_compat.is_reparse_link(sc_lst) or not stat.S_ISREG(sc_lst.st_mode):
            return None
    safe_db = _safe_realpath(str(db_path), wsl=wsl)
    if not safe_db:
        return None
    rem = remaining(deadline)
    if cancel_token is not None and cancel_token.is_cancelled():
        if raise_on_error:
            raise OperationCancelled(cancel_token.reason or "cancelled")
        return None
    if rem is not None and rem <= 0.0:
        if raise_on_error:
            raise TimeoutError("readonly sqlite deadline exceeded")
        return None
    lock_timeout = READONLY_SQLITE_TIMEOUT_SEC if rem is None else min(READONLY_SQLITE_TIMEOUT_SEC, rem)
    uri = f"{Path(safe_db).as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=lock_timeout, isolation_level=None)
        with contextlib.closing(conn.execute("PRAGMA query_only = ON")):
            pass
        return conn
    except (sqlite3.Error, OSError):
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        if raise_on_error:
            raise
        return None
    except BaseException:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        raise


@contextlib.contextmanager
def _guard_readonly_sqlite(
    conn: sqlite3.Connection,
    *,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
) -> Iterator[sqlite3.Connection]:
    """Guard an open read-only SQLite connection with progress handler + cross-thread ``interrupt()``.

    Only classifies ``sqlite3.OperationalError("interrupted")`` confirmed to be triggered by
    ``deadline`` or ``cancel_token`` as ``TimeoutError`` / ``OperationCancelled``; genuine database
    corruption or other SQLite errors propagate untouched. Always clears the progress handler,
    unbinds the cancel hook, and closes ``conn`` on exit.
    """
    state_lock = threading.Lock()
    closed = False
    guard_reason = ""

    def _progress() -> int:
        nonlocal guard_reason
        if cancel_token is not None and cancel_token.is_cancelled():
            guard_reason = "cancelled"
            return 1
        if deadline is not None and time.monotonic() >= deadline:
            guard_reason = "timeout"
            return 1
        return 0

    def _interrupt() -> None:
        nonlocal guard_reason
        with state_lock:
            if closed:
                return
            guard_reason = "cancelled"
            if hasattr(conn, "interrupt"):
                try:
                    conn.interrupt()
                except Exception:
                    pass

    hook_id = 0
    try:
        if (deadline is not None or cancel_token is not None) and hasattr(conn, "set_progress_handler"):
            conn.set_progress_handler(_progress, 1000)
        if cancel_token is not None:
            hook_id = cancel_token.register_abort(_interrupt)
        if cancel_token is not None and cancel_token.is_cancelled():
            raise OperationCancelled(cancel_token.reason or "cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("readonly sqlite deadline exceeded")
        yield conn
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            if guard_reason == "cancelled" or (
                cancel_token is not None and cancel_token.is_cancelled()
            ):
                reason = (cancel_token.reason if cancel_token is not None else "") or "cancelled"
                raise OperationCancelled(reason) from exc
            if guard_reason == "timeout" or (
                deadline is not None and time.monotonic() >= deadline
            ):
                raise TimeoutError("readonly sqlite query timed out") from exc
        raise
    finally:
        if cancel_token is not None and hook_id:
            with contextlib.suppress(Exception):
                cancel_token.unregister_abort(hook_id)
        with state_lock:
            closed = True
            if hasattr(conn, "set_progress_handler"):
                try:
                    conn.set_progress_handler(None, 0)
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass


@contextlib.contextmanager
def open_readonly_sqlite(
    db_path: Path,
    *,
    wsl: bool = False,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
    raise_on_error: bool = False,
) -> Iterator[sqlite3.Connection | None]:
    """Open and guard a local read-only SQLite connection with automatic cleanup."""
    if deadline is None and cancel_token is None and not raise_on_error:
        conn = _open_readonly_sqlite(db_path, wsl=wsl)
    else:
        conn = _open_readonly_sqlite(
            db_path,
            wsl=wsl,
            deadline=deadline,
            cancel_token=cancel_token,
            raise_on_error=raise_on_error,
        )
    if conn is None:
        yield None
        return
    with _guard_readonly_sqlite(conn, deadline=deadline, cancel_token=cancel_token) as guarded:
        yield guarded


def _get_sqlite_table_cols(conn: sqlite3.Connection, table_name: str) -> set[str]:
    with contextlib.closing(conn.execute(f"PRAGMA table_info({table_name})")) as info_cur:
        return {str(r[1]).lower() for r in info_cur.fetchall() if len(r) > 1}

def _decode_structured_workspace_uri(
    raw_u: str, *, wsl: bool, env: Mapping[str, str] | None = None
) -> str:
    """Parse structured local ``file://`` / WSL-host ``vscode-remote://wsl+...`` URIs or bare Windows drive paths."""
    s = (raw_u or "").strip()
    if not s or "\x00" in s or _is_unc_or_device_path_str(s):
        return ""
    if _is_win_drive_abs_path(s):
        if is_wsl_slow_mount_path(s, wsl=wsl):
            return ""
        return _normalize_cwd(s, wsl=wsl)
    try:
        parts = urllib.parse.urlsplit(s)
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme == "file":
        if parts.netloc and parts.netloc.lower() != "localhost":
            return ""
        path = urllib.parse.unquote(parts.path or "")
        if _is_unc_or_device_path_str(path):
            return ""
        path = _strip_file_uri_drive_slash(path)
    elif scheme == "vscode-remote":
        path = _decode_vscode_remote_wsl_path(parts, wsl=wsl, env=env)
        if not path:
            return ""
    else:
        return ""
    if (
        not (path.startswith("/") or _is_win_drive_abs_path(path))
        or "\x00" in path
        or _is_unc_or_device_path_str(path)
    ):
        return ""
    if is_wsl_slow_mount_path(path, wsl=wsl):
        return ""
    if _is_win_drive_abs_path(path):
        return _normalize_cwd(path, wsl=wsl)
    return path

def _validate_codex_local_cwd(
    raw_cwd: str, *, home: Path, wsl: bool, env: Mapping[str, str] | None = None
) -> str:
    """Validate a structured absolute local workspace path (or ``file://`` URI) from Codex DB."""
    s = (raw_cwd or "").strip()
    if not s or "\x00" in s or _is_unc_or_device_path_str(s):
        return ""
    if s.lower().startswith(("file://", "vscode-remote://")):
        s = _decode_structured_workspace_uri(s, wsl=wsl, env=env)
        if not s:
            return ""
    if (
        not (os.path.isabs(s) or _is_win_drive_abs_path(s))
        or _is_unc_or_device_path_str(s)
        or is_wsl_slow_mount_path(s, wsl=wsl)
    ):
        return ""
    safe_dir = _resolve_safe_local_dir(s, wsl=wsl)
    if not safe_dir or _is_broad_or_unsafe_workspace_dir(safe_dir, home, wsl=wsl):
        return ""
    return safe_dir

def read_workspace_skill_names(
    cwd: str,
    *,
    max_skills: int = S1_MAX_SKILLS,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Bounded one-level metadata scan of ``.agents/skills/*/SKILL.md`` without spawning Git."""
    eff_wsl = _effective_is_wsl(wsl, env)
    real_cwd = _resolve_safe_local_dir(cwd, wsl=eff_wsl)
    if not real_cwd:
        return []
    return _scan_local_skill_names_dir(real_cwd, max_skills=max_skills)


def read_repo_structure(
    cwd: str,
    *,
    timeout_sec: float = 2.0,
    max_files: int = S1_MAX_FILES,
    max_skills: int = S1_MAX_SKILLS,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
    timed_out_out: list[bool] | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(compact_relative_paths, skill_names)`` in one Git pass via shared S1 selector."""
    if cancel_token is not None and cancel_token.is_cancelled():
        if timed_out_out is not None:
            timed_out_out.append(True)
        return [], []
    eff_wsl = _effective_is_wsl(wsl, env)
    real_cwd = _resolve_safe_local_dir(cwd, wsl=eff_wsl)
    if not real_cwd:
        return [], []
    base = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", real_cwd]
    git_env = {**(env if env is not None else os.environ), "GIT_NO_LAZY_FETCH": "1"}

    def _run_nul(args: list[str]) -> tuple[list[str], bool]:
        if cancel_token is not None and cancel_token.is_cancelled():
            return [], True
        eff_to = step_timeout(timeout_sec, deadline, min_sec=0.05)
        if eff_to is None:
            return [], True
        try:
            proc = subprocess.run(
                [*base, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=eff_to,
                check=False,
                env=git_env,
                **_os_compat.hidden_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired:
            return [], True
        except OSError:
            return [], False
        if proc.returncode != 0:
            return [], False
        return _decode_nul_git_paths(proc.stdout, max_bytes=262144), False

    ls_entries, ls_timed_out = _run_nul(
        ["ls-files", "-z", "--", ":(glob)*", ":(glob)*/*", ":(glob)*/*/*", ":(glob)*/*/*/*"]
    )
    if ls_timed_out:
        if timed_out_out is not None:
            timed_out_out.append(True)
        return [], []
    if not ls_entries:
        return [], _scan_local_skill_names_dir(real_cwd, max_skills=max_skills)
    log_entries, log_timed_out = _run_nul(
        ["log", "-z", "-n", "12", "--no-merges", "--no-renames", "--name-only", "--format="]
    )
    if log_timed_out and timed_out_out is not None:
        timed_out_out.append(True)
    return select_repo_structure_from_git(
        ls_entries, log_entries, max_files=max_files, max_skills=max_skills
    )


def read_repo_core_files(
    cwd: str,
    *,
    timeout_sec: float = 2.0,
    max_files: int = S1_MAX_FILES,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Return up to ``max_files`` validated compact tracked relative paths when ``git status`` is clean."""
    files, _ = read_repo_structure(
        cwd, timeout_sec=timeout_sec, max_files=max_files, wsl=wsl, env=env
    )
    return files


def read_git_status_summary(
    cwd: str,
    *,
    timeout_sec: float = 1.5,
    max_lines: int = 40,
    wsl: bool | None = None,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    cancel_token: CancelToken | None = None,
    timed_out_out: list[bool] | None = None,
) -> tuple[str, list[str]]:
    """Run read-only ``git status --short`` (<= 1.5s timeout) and extract changed filenames."""
    if cancel_token is not None and cancel_token.is_cancelled():
        if timed_out_out is not None:
            timed_out_out.append(True)
        return "", []
    eff_to = step_timeout(timeout_sec, deadline, min_sec=0.05)
    if eff_to is None:
        if timed_out_out is not None:
            timed_out_out.append(True)
        return "", []
    eff_wsl = _effective_is_wsl(wsl, env)
    real_cwd = _resolve_safe_local_dir(cwd, wsl=eff_wsl)
    if not real_cwd:
        return "", []
    cmd = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-C",
        real_cwd,
        "status",
        "--short",
        "--untracked-files=normal",
    ]
    git_env = {**(env if env is not None else os.environ), "GIT_NO_LAZY_FETCH": "1"}
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=eff_to,
            check=False,
            env=git_env,
            **_os_compat.hidden_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        if timed_out_out is not None:
            timed_out_out.append(True)
        return "", []
    except OSError:
        return "", []

    if proc.returncode != 0:
        return "", []

    raw_lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
    kept_lines = [ln.rstrip() for ln in raw_lines if ln.strip()][:max_lines]
    hotwords: list[str] = []
    seen: set[str] = set()
    for ln in kept_lines:
        path_part = ln[3:].strip() if len(ln) > 3 else ln.strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"')
        base = os.path.basename(path_part.rstrip("/"))
        if base and (low := base.lower()) not in seen:
            seen.add(low)
            hotwords.append(base)

    return "\n".join(kept_lines), hotwords


def extract_turn_hotwords(
    turns: Sequence[tuple[str, str]], *, max_words: int = 24
) -> list[str]:
    """Extract recent technical identifiers, flags, model slugs, and filenames from clean turns."""
    found: list[str] = []
    seen_low: set[str] = set()
    for _, text in reversed(turns[-12:]):
        for m in _TECH_IDENT_RE.finditer(text):
            tok = _keep_tech_token(m)
            if tok and (low := tok.lower()) not in seen_low:
                seen_low.add(low)
                found.append(tok)
                if len(found) >= max_words:
                    return found
    return found
