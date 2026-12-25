"""Window title (OSC 2) and runtime session registry helper for Claude Code and Antigravity CLI."""
from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
from typing import Any, Callable, Mapping

from . import _os_compat
from . import _tmux
from .config import get_runtime_dir

_rprobe: Any = None
_sdisc: Any = None
_sreg: Any = None


def _ensure_session_helpers() -> None:
    global _rprobe, _sdisc, _sreg
    if _rprobe is None:
        from . import _remote_probe as mod_rprobe
        from . import session_discovery as mod_sdisc
        from . import session_registry as mod_sreg

        _rprobe = mod_rprobe
        _sdisc = mod_sdisc
        _sreg = mod_sreg

_SID_RE = re.compile(r"^[0-9a-f]{8}[0-9a-f-]{0,56}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CTRL_WS_RE = re.compile(r"[\r\n\t\v\f]+")
_WS_COLLAPSE_RE = re.compile(r"\s+")
_TITLE_META_TRANS = str.maketrans({"[": "(", "]": ")", "\u00b7": "-"})
_TITLE_MAX_CHARS = 36
_AGY_PBTXT_MAX_BYTES = 65536
_CLAUDE_TITLE_CHUNK_BYTES = 65536
_CLAUDE_TITLE_MAX_SCAN_BYTES = 4 * 1024 * 1024
_HOST_TAG_VAL_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")


def _resolve_ssh_host_tag(
    env: Mapping[str, str], *, explicit_env: bool, proc_root: Path
) -> str:
    """Return ``' [@<host_tag>]'`` when running inside an SSH session or with explicit host override."""
    override = _CTRL_RE.sub("", (env.get("AGENT_VOICE_INPUT_HOST_TAG") or "").strip()).lower().rstrip(".")
    if override and _HOST_TAG_VAL_RE.match(override):
        return f" [@{override}]"
    if not explicit_env and proc_root != Path("/proc"):
        return ""
    if not any((env.get(k) or "").strip() for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")):
        return ""
    raw_host = (env.get("HOSTNAME") or "").strip()
    if not raw_host and hasattr(os, "uname"):
        try:
            raw_host = os.uname().nodename
        except OSError:
            raw_host = ""
    if not raw_host:
        try:
            raw_host = socket.gethostname()
        except OSError:
            raw_host = ""
    short = _CTRL_RE.sub("", raw_host.strip()).lower().rstrip(".").split(".", 1)[0]
    if short and _HOST_TAG_VAL_RE.match(short):
        return f" [@{short}]"
    return ""


def _is_win_drive_str(raw: str) -> bool:
    return len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":" and (len(raw) == 2 or raw[2] in ("/", "\\"))


def _sanitize_title_segment(raw: str, *, max_chars: int = _TITLE_MAX_CHARS) -> str:
    """Strip control chars, neutralize title structure metachars ``[``, ``]``, ``·``, and bound length."""
    if not raw:
        return ""
    s = _CTRL_WS_RE.sub(" ", raw)
    s = _CTRL_RE.sub("", s)
    s = s.translate(_TITLE_META_TRANS)
    s = _WS_COLLAPSE_RE.sub(" ", s).strip()
    if not s:
        return ""
    if max_chars > 0 and len(s) > max_chars:
        if max_chars == 1:
            return s[:1]
        cut = s[: max_chars - 1].rstrip()
        s = (cut + "\u2026") if cut else s[:max_chars]
    return s


def _short_cwd(cwd: str, home: str) -> str:
    raw_cwd = (cwd or "").strip()
    raw_home = (home or "").strip()
    if not raw_cwd:
        return "~"
    if _is_win_drive_str(raw_cwd) or ("\\" in raw_cwd and not raw_cwd.startswith("/")):
        p_norm = raw_cwd.replace("\\", "/").rstrip("/")
        h_norm = raw_home.replace("\\", "/").rstrip("/") if raw_home else ""
        if not p_norm:
            return "~"
        if len(p_norm) == 2 and p_norm[1] == ":":
            return p_norm + "/"
        if h_norm and p_norm.lower() == h_norm.lower():
            return "~"
        base = p_norm.rsplit("/", 1)[-1]
        return _sanitize_title_segment(base, max_chars=48) or "~"

    if raw_cwd == "~":
        return "~"
    if raw_cwd.startswith("/") and not raw_cwd.rstrip("/"):
        return "/"
    p, h = raw_cwd.rstrip("/"), raw_home.rstrip("/")
    if not p or (h and p == h):
        return "~"
    base = p.rsplit("/", 1)[-1]
    return _sanitize_title_segment(base, max_chars=48) or "~"


_PBTXT_SIMPLE_ESCAPES: dict[int, int] = {
    ord("a"): 0x07,
    ord("b"): 0x08,
    ord("f"): 0x0C,
    ord("n"): 0x0A,
    ord("r"): 0x0D,
    ord("t"): 0x09,
    ord("v"): 0x0B,
    ord("\\"): ord("\\"),
    ord("'"): ord("'"),
    ord('"'): ord('"'),
    ord("?"): ord("?"),
}


def _unescape_pbtxt_string_literal(raw: bytes, start: int) -> tuple[bytes, int] | None:
    """Parse one protobuf text-format string literal starting at ``start`` (``"`` or ``'``)."""
    n = len(raw)
    if start >= n or raw[start] not in (ord('"'), ord("'")):
        return None
    quote = raw[start]
    i = start + 1
    out = bytearray()
    while i < n:
        b = raw[i]
        if b == quote:
            return bytes(out), i + 1
        if b in (0x0A, 0x0D):
            return None
        if b != ord("\\"):
            out.append(b)
            i += 1
            continue
        i += 1
        if i >= n:
            return None
        esc = raw[i]
        if esc in _PBTXT_SIMPLE_ESCAPES:
            out.append(_PBTXT_SIMPLE_ESCAPES[esc])
            i += 1
        elif 0x30 <= esc <= 0x37:  # 1-3 octal digits -> single raw byte
            val = esc - 0x30
            i += 1
            for _ in range(2):
                if i < n and 0x30 <= raw[i] <= 0x37:
                    val = (val << 3) | (raw[i] - 0x30)
                    i += 1
                else:
                    break
            out.append(val & 0xFF)
        elif esc in (ord("x"), ord("X")):
            i += 1
            hex_start = i
            while i < n and i - hex_start < 2 and chr(raw[i]) in "0123456789abcdefABCDEF":
                i += 1
            if i == hex_start:
                return None
            out.append(int(raw[hex_start:i], 16) & 0xFF)
        elif esc in (ord("u"), ord("U")):
            need = 4 if esc == ord("u") else 8
            i += 1
            if i + need > n:
                return None
            hex_slice = raw[i : i + need]
            try:
                cp = int(hex_slice, 16)
            except ValueError:
                return None
            i += need
            if esc == ord("u") and 0xD800 <= cp <= 0xDBFF:
                if i + 6 <= n and raw[i : i + 2] == b"\\u":
                    try:
                        low = int(raw[i + 2 : i + 6], 16)
                    except ValueError:
                        low = -1
                    if 0xDC00 <= low <= 0xDFFF:
                        cp = 0x10000 + ((cp - 0xD800) << 10) + (low - 0xDC00)
                        i += 6
            if 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
                out.extend(chr(cp).encode("utf-8"))
            else:
                out.extend(b"\xef\xbf\xbd")
        else:
            out.append(esc)
            i += 1
    return None


def _skip_pbtxt_ws_and_comments(raw: bytes, i: int) -> int:
    n = len(raw)
    while i < n:
        b = raw[i]
        if b in (0x20, 0x09, 0x0A, 0x0D, 0x0B, 0x0C):
            i += 1
        elif b == ord("#"):
            nl = raw.find(b"\n", i + 1)
            i = n if nl < 0 else nl + 1
        else:
            break
    return i


def _parse_pbtxt_top_level_title(raw: bytes) -> str:
    """Extract top-level ``title: "..."`` from protobuf text format (pure stdlib, byte-accurate UTF-8)."""
    if not raw or b"title" not in raw:
        return ""
    n = len(raw)
    i = 0
    depth = 0
    last_title = ""
    while i < n:
        i = _skip_pbtxt_ws_and_comments(raw, i)
        if i >= n:
            break
        b = raw[i]
        if b in (ord("{"), ord("<")):
            depth += 1
            i += 1
            continue
        if b in (ord("}"), ord(">")):
            depth = max(0, depth - 1)
            i += 1
            continue
        if b in (ord('"'), ord("'")):
            parsed = _unescape_pbtxt_string_literal(raw, i)
            if parsed is None:
                return last_title
            i = parsed[1]
            continue
        if (0x41 <= b <= 0x5A) or (0x61 <= b <= 0x7A) or b == ord("_"):
            id_start = i
            i += 1
            while i < n and (
                (0x41 <= raw[i] <= 0x5A)
                or (0x61 <= raw[i] <= 0x7A)
                or (0x30 <= raw[i] <= 0x39)
                or raw[i] == ord("_")
            ):
                i += 1
            if depth == 0 and raw[id_start:i] == b"title":
                j = _skip_pbtxt_ws_and_comments(raw, i)
                if j < n and raw[j] == ord(":"):
                    j = _skip_pbtxt_ws_and_comments(raw, j + 1)
                    if j < n and raw[j] in (ord('"'), ord("'")):
                        buf = bytearray()
                        ok = False
                        while j < n and raw[j] in (ord('"'), ord("'")):
                            parsed = _unescape_pbtxt_string_literal(raw, j)
                            if parsed is None:
                                ok = False
                                break
                            buf.extend(parsed[0])
                            ok = True
                            j = _skip_pbtxt_ws_and_comments(raw, parsed[1])
                        if ok:
                            last_title = buf.decode("utf-8", errors="replace")
                            i = j
                            continue
            continue
        i += 1
    return last_title


def _read_agy_session_title(home: Path, cid: str) -> str:
    """Read local ``agy`` conversation title from ``annotations/<cid>.pbtxt`` (zero network, bounded)."""
    if not cid or "/" in cid or "\\" in cid or ".." in cid or "\x00" in cid or not _SID_RE.match(cid):
        return ""
    ann_dir = home / ".gemini" / "antigravity-cli" / "annotations"
    pbtxt_path = ann_dir / f"{cid}.pbtxt"
    try:
        dir_lst = os.lstat(ann_dir)
        if _os_compat.is_reparse_link(dir_lst) or not stat.S_ISDIR(dir_lst.st_mode):
            return ""
        lst = os.lstat(pbtxt_path)
        if (
            _os_compat.is_reparse_link(lst)
            or not stat.S_ISREG(lst.st_mode)
            or lst.st_size <= 0
            or lst.st_size > _AGY_PBTXT_MAX_BYTES
        ):
            return ""
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(pbtxt_path, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_size <= 0 or fst.st_size > _AGY_PBTXT_MAX_BYTES:
                return ""
            chunks: list[bytes] = []
            total = 0
            while total <= _AGY_PBTXT_MAX_BYTES:
                part = os.read(fd, _AGY_PBTXT_MAX_BYTES + 1 - total)
                if not part:
                    break
                chunks.append(part)
                total += len(part)
        finally:
            os.close(fd)
        if total <= 0 or total > _AGY_PBTXT_MAX_BYTES:
            return ""
        return _parse_pbtxt_top_level_title(b"".join(chunks))
    except OSError:
        return ""


def _read_claude_session_title(
    transcript_path: str,
    *,
    chunk_bytes: int = _CLAUDE_TITLE_CHUNK_BYTES,
    max_scan_bytes: int = _CLAUDE_TITLE_MAX_SCAN_BYTES,
) -> str:
    """Reverse-scan Claude ``.jsonl`` from EOF (bounded) for latest ``custom-title`` or fallback ``ai-title``."""
    raw_tp = (transcript_path or "").strip()
    if not raw_tp:
        return ""
    _ensure_session_helpers()
    if _rprobe._is_unc_or_device_path_str(raw_tp):
        return ""
    eff_chunk = max(256, int(chunk_bytes))
    eff_budget = max(eff_chunk, int(max_scan_bytes))
    try:
        lst = os.lstat(raw_tp)
        if _os_compat.is_reparse_link(lst) or not stat.S_ISREG(lst.st_mode) or lst.st_size <= 0:
            return ""
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(raw_tp, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_size <= 0:
                return ""
            file_size = fst.st_size
            scan_floor = max(0, file_size - eff_budget)
            pos = file_size
            carry = b""
            ai_title = ""
            with os.fdopen(fd, "rb", closefd=False) as fp:
                while pos > scan_floor:
                    read_start = max(scan_floor, pos - eff_chunk)
                    fp.seek(read_start)
                    chunk = fp.read(pos - read_start)
                    if not chunk:
                        break
                    buf = chunk + carry
                    lines = buf.split(b"\n")
                    if read_start > 0:
                        carry = lines[0]
                        iter_lines = lines[1:]
                    else:
                        carry = b""
                        iter_lines = lines
                    for raw_line in reversed(iter_lines):
                        if b"custom-title" not in raw_line and b"ai-title" not in raw_line:
                            continue
                        try:
                            obj = json.loads(raw_line.decode("utf-8", errors="replace").strip())
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(obj, dict):
                            continue
                        rec_type = obj.get("type")
                        if rec_type == "custom-title":
                            val = obj.get("customTitle")
                            if isinstance(val, str) and val.strip():
                                return val
                        elif rec_type == "ai-title" and not ai_title:
                            val = obj.get("aiTitle")
                            if isinstance(val, str) and val.strip():
                                ai_title = val
                    pos = read_start
            return ai_title
        finally:
            os.close(fd)
    except OSError:
        return ""


def _proc_info(pid_dir: Path) -> tuple[str, int, int, int, list[str]] | None:
    try:
        txt = (pid_dir / "stat").read_text(encoding="utf-8", errors="replace")
        lp, rp = txt.find("("), txt.rfind(")")
        if lp < 0 or rp <= lp:
            return None
        f = txt[rp + 2 :].split()
        raw = (pid_dir / "cmdline").read_bytes() if (pid_dir / "cmdline").exists() else b""
        return (
            txt[lp + 1 : rp],
            int(f[1]),
            int(f[3]),
            int(f[4]),
            [a.decode("utf-8", errors="ignore") for a in raw.split(b"\x00") if a],
        )
    except (OSError, ValueError, IndexError):
        return None


def _is_test_runner_proc(comm: str, args: list[str]) -> bool:
    if comm in ("pytest", "py.test"):
        return True
    for i, a in enumerate(args[:6]):
        base = os.path.basename(a)
        if base in ("pytest", "py.test") or (base.startswith("test_") and base.endswith(".py")):
            return True
        if a == "-m" and i + 1 < len(args) and args[i + 1].split(".")[0] in ("unittest", "pytest"):
            return True
    return False


def _has_proc_tty(pdir: Path, tty_nr: int, *, allow_fixture_tty: bool = False) -> bool:
    if tty_nr > 0:
        return True
    _ensure_session_helpers()
    for fn in ("0", "2"):
        t = _rprobe._readlink_clean(pdir / "fd" / fn)
        if not t or t == "/dev/null":
            continue
        if t.startswith("/dev/pts/") or (t.startswith("/dev/tty") and t != "/dev/tty"):
            return True
        if allow_fixture_tty and os.path.basename(t).lower().startswith(("pts", "tty")):
            return True
    return False


def _walk_ancestor(
    pid0: int, proc_root: Path, pred: Callable[[str, list[str]], bool]
) -> tuple[int, list[str]]:
    _ensure_session_helpers()
    cur, seen = pid0, set()
    use_proc = proc_root.is_dir()
    allow_fixture_tty = use_proc and proc_root != Path("/proc")
    stop_after_this = False
    for _ in range(32):
        if cur <= 1 or cur in seen:
            break
        seen.add(cur)
        if use_proc:
            pdir = proc_root / str(cur)
            info = _proc_info(pdir)
            if info is None:
                break
            comm, ppid, psid, tty_nr, argv = info
            is_sl = cur == psid
            has_tty = _has_proc_tty(pdir, tty_nr, allow_fixture_tty=allow_fixture_tty)
        else:
            pinfo = _sdisc.ps_proc_info(cur)
            if pinfo is None:
                break
            comm, ppid, tty_path, argv, is_sl = pinfo
            has_tty = bool(tty_path)
        if pred(comm, argv):
            return cur, argv
        if _is_test_runner_proc(comm, argv) or stop_after_this or ppid <= 1:
            break
        if is_sl:
            if has_tty:
                break
            stop_after_this = True
        cur = ppid
    return 0, []


_WIN_DIRECT_CLI_NAMES: dict[str, tuple[str, ...]] = {
    "claude": ("claude", "claude.exe"),
    "agy": ("agy", "agy.exe", "antigravity", "antigravity.exe"),
    "codex": ("codex", "codex.exe"),
}
_WIN_RUNTIME_WRAPPERS: frozenset[str] = frozenset({"node", "bun", "deno"})


def _match_cached_windows_ancestor(
    rt_dir: Path,
    *,
    cli: str,
    sid: str,
    chain: Sequence[tuple[int, str]],
) -> tuple[int, int]:
    """Fast path: reuse verified live ancestor ``(pid, pid_created_at)`` from trusted registry to skip repeat CIM calls."""
    if not sid or not chain:
        return 0, 0
    reg_file = rt_dir / "sessions" / f"{cli}-{sid[:8]}.json"
    if not reg_file.is_file():
        return 0, 0
    rec = _sreg._read_trusted_local_registry_json(reg_file)
    if not isinstance(rec, dict):
        return 0, 0
    if str(rec.get("cli") or "").strip().lower() != cli:
        return 0, 0
    if str(rec.get("session_id") or "").strip().lower() != sid:
        return 0, 0
    reg_pid = _sreg._extract_record_pid(rec)
    reg_created = _sreg._clean_pos_int(rec.get("pid_created_at"))
    if reg_pid <= 0 or reg_created <= 0:
        return 0, 0
    if not any(anc_pid == reg_pid for anc_pid, _ in chain):
        return 0, 0
    cur_created = _os_compat.get_windows_process_creation_time(reg_pid)
    if cur_created != reg_created:
        return 0, 0
    return reg_pid, reg_created


def _find_ancestor_cli(
    pid0: int,
    proc_root: Path,
    target_cli: str,
    *,
    win_chain: Sequence[tuple[int, str]] | None = None,
) -> tuple[int, list[str]]:
    _ensure_session_helpers()
    if not _os_compat.is_wsl_or_posix_host():
        direct_names = {n.lower() for n in _WIN_DIRECT_CLI_NAMES.get(target_cli, (target_cli,))}
        chain = list(win_chain) if win_chain is not None else _os_compat.iter_windows_ancestor_chain(start_pid=pid0)
        direct_pid = 0
        wrapper_cands: list[tuple[int, str]] = []
        for anc_pid, exe_name in chain:
            base = exe_name.replace("\\", "/").rsplit("/", 1)[-1].lower()
            stem = base[:-4] if base.endswith(".exe") else base
            if direct_pid == 0 and (base in direct_names or stem in direct_names):
                direct_pid = anc_pid
                break
            if stem in _WIN_RUNTIME_WRAPPERS:
                wrapper_cands.append((anc_pid, stem))
        if direct_pid > 0:
            argv = _os_compat.read_windows_process_cmdline(direct_pid)
            if argv:
                return direct_pid, argv
            return 0, []
        if not wrapper_cands:
            return 0, []
        cmdlines = _os_compat.read_windows_process_cmdlines([p for p, _ in wrapper_cands])
        for anc_pid, stem in wrapper_cands:
            argv = cmdlines.get(anc_pid)
            if not argv:
                continue
            cli_k, eff = _rprobe._match_cli_process(stem, argv)
            if cli_k == target_cli:
                return anc_pid, eff
        return 0, []

    eff_box: list[str] = []

    def _pred(comm: str, argv: list[str]) -> bool:
        cli_k, eff = _rprobe._match_cli_process(comm, argv)
        if cli_k == target_cli:
            eff_box[:] = eff
            return True
        return False

    pid, raw_args = _walk_ancestor(pid0, proc_root, _pred)
    return pid, (eff_box if pid else raw_args)


def _find_tty(start_pid: int, proc_root: Path) -> str:
    _ensure_session_helpers()
    if not _os_compat.is_wsl_or_posix_host():
        return ""
    if not proc_root.is_dir():
        cur, seen = start_pid, set()
        for _ in range(32):
            if cur <= 1 or cur in seen:
                break
            seen.add(cur)
            pinfo = _sdisc.ps_proc_info(cur)
            if pinfo is None:
                break
            _comm, ppid, tty_path, _argv, is_sess_leader = pinfo
            if tty_path:
                return tty_path
            if is_sess_leader or ppid <= 1:
                break
            cur = ppid
        return ""
    allow_fixture_tty = proc_root != Path("/proc")
    info0 = _proc_info(proc_root / str(start_pid))
    if info0 is None:
        return ""
    origin_psid, cur, seen = info0[2], start_pid, set()
    for _ in range(32):
        if cur <= 1 or cur in seen:
            break
        seen.add(cur)
        pdir = proc_root / str(cur)
        info = _proc_info(pdir)
        if info is None or (origin_psid > 0 and info[2] != origin_psid):
            break
        _, ppid, psid, tty_nr, _ = info
        if tty_nr > 0:
            maj, minr = (tty_nr >> 8) & 0xFFF, (tty_nr & 0xFF) | ((tty_nr >> 12) & 0xFFF00)
            pts = f"/dev/pts/{(maj - 136) * 256 + minr}"
            if 136 <= maj <= 143 and os.path.exists(pts):
                return pts
        for fn in ("0", "2"):
            t = _rprobe._readlink_clean(pdir / "fd" / fn)
            if not t or t == "/dev/null":
                continue
            is_dev_tty = t.startswith("/dev/pts/") or (
                t.startswith("/dev/tty") and t != "/dev/tty"
            )
            is_fixture = allow_fixture_tty and os.path.basename(t).lower().startswith(
                ("pts", "tty")
            )
            if (is_dev_tty or is_fixture) and os.path.exists(t):
                return t
        if cur == psid or ppid <= 1:
            break
        cur = ppid
    return ""


def write_osc2(tty_path: str, title: str) -> bool:
    clean_title = _CTRL_RE.sub("", title)
    if not tty_path:
        if not _os_compat.is_wsl_or_posix_host():
            return _os_compat.write_windows_console_osc2(clean_title)
        return False
    try:
        if not stat.S_ISCHR(os.stat(tty_path).st_mode):
            return False
        flags = (
            os.O_WRONLY
            | getattr(os, "O_NOCTTY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(tty_path, flags)
        try:
            os.write(fd, f"\033]2;{clean_title}\007".encode("utf-8"))
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def _escape_tmux_title_arg(title: str) -> str:
    """Escape ``#`` for tmux format expansion and trailing ``;`` for tmux argv parsing."""
    s = _CTRL_RE.sub("", title).replace("#", "##")
    if s.endswith(";"):
        s = s[:-1] + r"\;"
    return s


def parse_tmux_env(env: Mapping[str, str]) -> tuple[str, str]:
    """Return ``(tmux_socket, tmux_pane)`` when ``TMUX_PANE`` is a valid ``%<id>`` pane token."""
    pane = _CTRL_RE.sub("", (env.get("TMUX_PANE") or "").strip())
    if not _tmux._TMUX_PANE_ID_RE.match(pane):
        return "", ""
    sock = _tmux.parse_tmux_socket_from_env(env.get("TMUX") or "")
    return sock, pane


def _resolve_and_sync_tmux_pane(
    env: Mapping[str, str],
    *,
    tty_path: str,
    title: str,
    proc_root: Path,
    explicit_env: bool,
) -> tuple[str, str]:
    """Verify ``TMUX_PANE`` matches ``tty_path`` on live servers and sync ``#{pane_title}``."""
    if not tty_path:
        return "", ""
    if not explicit_env and proc_root != Path("/proc"):
        return "", ""
    sock, pane = parse_tmux_env(env)
    if not pane:
        return "", ""

    is_live_sock = bool(sock and _tmux._is_live_owned_socket(sock))
    if not is_live_sock:
        if explicit_env and proc_root != Path("/proc"):
            return sock, pane
        return "", ""

    tmux_bin = _tmux.resolve_tmux_bin(env)
    if not tmux_bin:
        return "", ""

    sock_arg = _tmux.preferred_tmux_socket_arg(sock)
    child_env = {k: v for k, v in env.items() if k not in ("TMUX", "TMUX_PANE")}
    try:
        probe = subprocess.run(
            [tmux_bin, "-S", sock_arg, "display-message", "-p", "-t", pane, "#{pane_tty}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=child_env,
            timeout=1.0,
            check=False,
        )
        if probe.returncode != 0:
            return "", ""
        pane_tty = probe.stdout.decode("utf-8", errors="ignore").strip()
        if not pane_tty or not _tmux._norm_same_path(pane_tty, tty_path):
            return "", ""
        # Verified in tmux 3.2a: `select-pane -t <pane> -T <title>` updates #{pane_title} only
        # and never changes pane_active or pane_last focus state.
        subprocess.run(
            [
                tmux_bin,
                "-S",
                sock_arg,
                "select-pane",
                "-t",
                pane,
                "-T",
                _escape_tmux_title_arg(title),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=child_env,
            timeout=1.0,
            check=False,
        )
        return sock_arg, pane
    except (OSError, subprocess.SubprocessError):
        return "", ""


def _payload_cwd(payload: Mapping[str, Any]) -> str:
    wp, ws = payload.get("workspacePaths"), payload.get("workspace")
    w0 = wp[0] if isinstance(wp, list) and wp and isinstance(wp[0], str) else ""
    return str(
        payload.get("cwd")
        or w0
        or (ws.get("current_dir") if isinstance(ws, dict) else "")
        or ""
    ).strip()


def _publish_terminal_session(
    *,
    cli: str,
    sid: str,
    cwd: str,
    transcript_path: str,
    tty_path: str,
    agent_pid: int,
    pid_created_at: int,
    runtime_dir: Path,
    home: Path,
    env: Mapping[str, str],
    proc_root: Path,
    explicit_env: bool,
    session_title: str = "",
) -> bool:
    repo = _short_cwd(cwd, str(home))
    title_snippet = _sanitize_title_segment(session_title, max_chars=_TITLE_MAX_CHARS)
    host_sfx = _resolve_ssh_host_tag(env, explicit_env=explicit_env, proc_root=proc_root)
    if title_snippet:
        title = f"{cli} [#{sid[:8]}] · {repo} · {title_snippet}{host_sfx}"
    else:
        title = f"{cli} [#{sid[:8]}] · {repo}{host_sfx}"
    tmux_sock, tmux_pane = _resolve_and_sync_tmux_pane(
        env,
        tty_path=tty_path,
        title=title,
        proc_root=proc_root,
        explicit_env=explicit_env,
    )
    if transcript_path:
        _sreg.write_session_registry_entry(
            runtime_dir,
            cli=cli,
            session_id=sid,
            jsonl_path=transcript_path,
            cwd=cwd,
            tmux_pane=tmux_pane,
            tmux_socket=tmux_sock,
            tty=tty_path,
            agent_pid=agent_pid,
            pid_created_at=pid_created_at,
        )
    write_osc2(tty_path, title)
    return True


def update_agy_session(
    payload: Mapping[str, Any],
    *,
    home: Path | None = None,
    proc_root: Path = Path("/proc"),
    runtime_dir: Path | None = None,
    start_pid: int | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    eff_env = os.environ if env is None else env
    cid = (
        str(
            payload.get("conversationId")
            or payload.get("conversation_id")
            or payload.get("sessionId")
            or payload.get("session_id")
            or ""
        )
        .strip()
        .lower()
    )
    if not _SID_RE.match(cid):
        return False
    eff_home = home or Path(_os_compat.resolve_env_home(eff_env) or os.path.expanduser("~"))
    lock_file = eff_home / ".gemini" / "antigravity-cli" / "presence" / f"{cid}.lock"
    try:
        lock_lst = os.lstat(lock_file)
    except OSError:
        return False
    if _os_compat.is_reparse_link(lock_lst) or not stat.S_ISREG(lock_lst.st_mode):
        return False
    _ensure_session_helpers()
    resolved = _rprobe._resolve_agy_transcript_path(eff_home, cid)
    raw_tp = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
    if raw_tp and _rprobe._is_unc_or_device_path_str(raw_tp):
        raw_tp = ""
    tp_str = (
        str(resolved)
        if resolved
        else (
            raw_tp
            if raw_tp and os.path.isfile(raw_tp)
            else str(_sdisc._default_agy_expected_transcript_path(eff_home, cid))
        )
    )
    if os.path.isfile(tp_str) and _sdisc._is_agy_transcript_subagent(tp_str):
        return False
    cwd, pid0 = _payload_cwd(payload), (os.getpid() if start_pid is None else start_pid)
    agent_pid = 0
    pid_created_at = 0
    rt = runtime_dir if runtime_dir is not None else get_runtime_dir(eff_env, create=False)
    if not _os_compat.is_wsl_or_posix_host():
        win_chain = _os_compat.iter_windows_ancestor_chain(start_pid=pid0)
        cached_pid, cached_created = _match_cached_windows_ancestor(
            rt, cli="agy", sid=cid, chain=win_chain
        )
        if cached_pid > 0 and cached_created > 0:
            agy_pid = cached_pid
            pid_created_at = cached_created
        else:
            agy_pid, eff_args = _find_ancestor_cli(pid0, proc_root, "agy", win_chain=win_chain)
            if agy_pid <= 0 or _sdisc._is_headless_cli_invocation("agy", eff_args):
                return False
            pid_created_at = _os_compat.get_windows_process_creation_time(agy_pid)
            if pid_created_at <= 0:
                return False
        if (
            _os_compat.verify_windows_agy_presence_lock(
                lock_file, owner_pid=agy_pid, owner_created_at=pid_created_at
            )
            != "valid"
        ):
            return False
        agent_pid = agy_pid
        tty_path = ""
    elif proc_root.is_dir():
        tty0 = _find_tty(pid0, proc_root)
        agy_pid, eff_args = _find_ancestor_cli(pid0, proc_root, "agy")
        if not agy_pid or _sdisc._is_headless_cli_invocation("agy", eff_args):
            return False
        anc_tty = _find_tty(agy_pid, proc_root)
        if tty0 and anc_tty and not _tmux._norm_same_path(tty0, anc_tty):
            return False
        agy_dir, lock_real, sfx = (
            proc_root / str(agy_pid),
            os.path.realpath(lock_file),
            f"/presence/{cid}.lock",
        )
        try:
            fds = [
                _rprobe._readlink_clean(agy_dir / "fd" / fn)
                for fn in os.listdir(agy_dir / "fd")
            ]
        except OSError:
            return False
        if not any(
            t
            and (
                t == str(lock_file)
                or t.replace("\\", "/").endswith(sfx)
                or os.path.realpath(t) == lock_real
            )
            for t in fds
        ):
            return False
        cwd = cwd or _rprobe._readlink_clean(agy_dir / "cwd")
        tty_path = anc_tty or tty0
        agent_pid = agy_pid
    else:
        try:
            if not _sdisc.is_agy_presence_lock_held_nonproc(lock_file):
                return False
        except (NotImplementedError, OSError):
            return False
        tty0 = _find_tty(pid0, proc_root)
        agy_pid, eff_args = _find_ancestor_cli(pid0, proc_root, "agy")
        tty_path = tty0
        if agy_pid:
            anc_tty = _find_tty(agy_pid, proc_root)
            if not (tty0 and anc_tty and not _tmux._norm_same_path(tty0, anc_tty)):
                if _sdisc._is_headless_cli_invocation("agy", eff_args):
                    return False
                cwd = cwd or _sdisc._query_pid_cwd_nonproc(agy_pid)
                agent_pid = agy_pid
                tty_path = anc_tty or tty0
    return _publish_terminal_session(
        cli="agy",
        sid=cid,
        cwd=cwd,
        transcript_path=tp_str,
        tty_path=tty_path,
        agent_pid=agent_pid,
        pid_created_at=pid_created_at,
        runtime_dir=rt,
        home=eff_home,
        env=eff_env,
        proc_root=proc_root,
        explicit_env=(env is not None),
        session_title=_read_agy_session_title(eff_home, cid),
    )


def update_claude_session(
    payload: Mapping[str, Any],
    *,
    home: Path | None = None,
    proc_root: Path = Path("/proc"),
    runtime_dir: Path | None = None,
    start_pid: int | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    eff_env = os.environ if env is None else env
    sid = str(payload.get("session_id") or payload.get("sessionId") or "").strip().lower()
    if (payload.get("agent_id") or payload.get("agentId") or "") or not _SID_RE.match(sid):
        return False
    _ensure_session_helpers()
    eff_home = home or Path(_os_compat.resolve_env_home(eff_env) or os.path.expanduser("~"))
    cwd = _payload_cwd(payload)
    tp = str(payload.get("transcript_path") or payload.get("transcriptPath") or "").strip()
    if tp and _rprobe._is_unc_or_device_path_str(tp):
        return False
    if not tp and cwd:
        encs = _rprobe.encode_claude_project_dir(cwd)
        tp = str(eff_home / ".claude" / "projects" / encs[0] / f"{sid}.jsonl") if encs else ""
    if tp and os.path.basename(tp).lower().startswith("agent-"):
        return False
    if (
        tp
        and os.path.isfile(tp)
        and os.path.getsize(tp) > 0
        and not _rprobe._read_claude_root_meta(tp, allow_empty_or_meta_only=True)[0]
    ):
        return False
    pid0 = os.getpid() if start_pid is None else start_pid
    agent_pid = 0
    pid_created_at = 0
    rt = runtime_dir if runtime_dir is not None else get_runtime_dir(eff_env, create=False)
    if not _os_compat.is_wsl_or_posix_host():
        win_chain = _os_compat.iter_windows_ancestor_chain(start_pid=pid0)
        cached_pid, cached_created = _match_cached_windows_ancestor(
            rt, cli="claude", sid=sid, chain=win_chain
        )
        if cached_pid > 0 and cached_created > 0:
            cl_pid = cached_pid
            pid_created_at = cached_created
        else:
            cl_pid, eff_args = _find_ancestor_cli(pid0, proc_root, "claude", win_chain=win_chain)
            if cl_pid <= 0 or _sdisc._is_headless_cli_invocation("claude", eff_args):
                return False
            pid_created_at = _os_compat.get_windows_process_creation_time(cl_pid)
            if pid_created_at <= 0:
                return False
        agent_pid = cl_pid
        tty_path = ""
    else:
        tty0 = _find_tty(pid0, proc_root)
        tty_path = tty0
        cl_pid, eff_args = _find_ancestor_cli(pid0, proc_root, "claude")
        if cl_pid:
            anc_tty = _find_tty(cl_pid, proc_root)
            # Ignore ancestor across a setsid + fresh PTY boundary (e.g. isolated PTY unit tests)
            if not (tty0 and anc_tty and not _tmux._norm_same_path(tty0, anc_tty)):
                if _sdisc._is_headless_cli_invocation("claude", eff_args):
                    return False
                agent_pid = cl_pid
                tty_path = anc_tty or tty0
                if not cwd:
                    cwd = (
                        _rprobe._readlink_clean(proc_root / str(cl_pid) / "cwd")
                        if proc_root.is_dir()
                        else _sdisc._query_pid_cwd_nonproc(cl_pid)
                    )
                    if not tp and cwd:
                        encs = _rprobe.encode_claude_project_dir(cwd)
                        tp = (
                            str(eff_home / ".claude" / "projects" / encs[0] / f"{sid}.jsonl")
                            if encs
                            else ""
                        )
    return _publish_terminal_session(
        cli="claude",
        sid=sid,
        cwd=cwd,
        transcript_path=tp,
        tty_path=tty_path,
        agent_pid=agent_pid,
        pid_created_at=pid_created_at,
        runtime_dir=rt,
        home=eff_home,
        env=eff_env,
        proc_root=proc_root,
        explicit_env=(env is not None),
        session_title=_read_claude_session_title(tp),
    )


def run_session_hook(
    cli_mode: str = "auto",
    *,
    stdin_text: str | None = None,
    quiet_stdout: bool = False,
    env: Mapping[str, str] | None = None,
) -> int:
    """Execute hook update safely (never fails caller hook; respects per-CLI stdout contract)."""
    mode = (cli_mode or "auto").strip().lower()
    emit_json = mode in ("agy", "gemini")
    try:
        if stdin_text is None:
            in_buf = getattr(sys.stdin, "buffer", None)
            if in_buf is not None:
                raw = in_buf.read().decode("utf-8", errors="replace")
            else:
                raw = sys.stdin.read()
        else:
            raw = stdin_text
        raw = raw.lstrip("\ufeff")
        data = json.loads(raw) if raw.strip() else {}
        if isinstance(data, dict):
            if mode in ("agy", "gemini"):
                update_agy_session(data, env=env)
            elif mode == "claude":
                update_claude_session(data, env=env)
            else:
                if "conversationId" in data or "conversation_id" in data:
                    emit_json = True
                    update_agy_session(data, env=env)
                elif "session_id" in data or "sessionId" in data:
                    emit_json = False
                    update_claude_session(data, env=env)
    except Exception:
        pass
    if emit_json and not quiet_stdout:
        out_buf = getattr(sys.stdout, "buffer", None)
        if out_buf is not None:
            out_buf.write(b"{}\n")
            out_buf.flush()
        else:
            sys.stdout.write("{}\n")
            sys.stdout.flush()
    return 0


def main() -> None:
    run_session_hook("agy")


if __name__ == "__main__":
    main()
