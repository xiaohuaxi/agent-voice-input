"""Local foreground remote-session detection, window title/argv SSH parsing, and hostnames."""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
import socket
from typing import Collection, Iterable, Mapping, Sequence

from .app_scope import (
    is_dedicated_ssh_client_window,
    is_remote_ide_window,
    is_windows_terminal_process,
    strip_managed_hook_session_title,
)

_SSH_CLIENT_BINS = frozenset({"ssh", "ssh.exe", "autossh", "mosh-client", "slogin", "et"})
_NON_INTERACTIVE_SSH_CMDS = frozenset(
    {"git-upload-pack", "git-receive-pack", "git-upload-archive", "sftp-server", "scp"}
)
# OpenSSH flags that consume a separate argument when not attached (e.g. `-p 2222`)
_SSH_ARG_FLAGS = frozenset(list("BbcDEeFIiJLlmOopQRSWw"))
# Eternal Terminal (`et`) CLI flags (short/long value-taking options & local-only flags)
# Note: `-t` requests a PTY (no argument); tunnels use `-L`/`--tunnel` and `-r`/`-R`/`--reversetunnel`.
_ET_SHORT_ARG_FLAGS = frozenset(list("upcrLlojR"))
_ET_LONG_ARG_FLAGS = frozenset(
    {
        "--username",
        "--port",
        "--command",
        "--initial-dir",
        "--tunnel",
        "--reversetunnel",
        "--jport",
        "--jumphost",
        "--logdir",
        "--ssh-option",
        "--ssh-config",
        "--serverfifo",
        "--host",
        "--prefix",
        "--cfgfile",
        "--terminal-path",
        "--name",
        "--attach",
    }
)
_ET_NON_INTERACTIVE_FLAGS = frozenset({"--help", "--version", "--list", "--kill", "--no-terminal"})

_HOST_TAG_RE = re.compile(r"\[@([A-Za-z0-9_][A-Za-z0-9._-]{0,63})\](?=$|[^0-9A-Za-z_])")
_BRACKET_AT_START_RE = re.compile(r"\[@")
_SSH_IDE_HOST_RE = re.compile(r"\[\s*SSH\s*:\s*([A-Za-z0-9_][A-Za-z0-9._-]{0,127})\s*\]", re.IGNORECASE)
_TAB_PREFIX_RE = re.compile(
    r"^(?:\[\d+/\d+\]\s+|\[\d+:\d+(?:\.\d+)?\*?\]\s+|\d+:\d+(?:\.\d+)?\*?\s+|[\u25cf\u2022*]\s+)+"
)
_ELEVATION_PREFIX_RE = re.compile(r"^(?:Administrator:\s+|管理员:\s*)", re.IGNORECASE)
_WIN_SHELL_TAG_PREFIX_RE = re.compile(r"^(?:(?:PS|pwsh|powershell|cmd)\s*(?:[·|]\s*|\s+))", re.IGNORECASE)
_EXPLICIT_WIN_SHELL_PROMPT_RE = re.compile(
    r"^(?:(?:pwsh|powershell|cmd)\s*[·|]\s*|PS\s+(?:[A-Za-z]:[/\\]|~(?:[/\\]|$)|[/\\]{2})|[A-Za-z]:[/\\])",
    re.IGNORECASE,
)
_TRAILING_TAG_HEAD_RE = re.compile(r"(?:#|§|@|(?:agy|gemini|claude|codex):)", re.IGNORECASE)


def _strip_trailing_tags(text: str) -> str:
    """Linear-time O(N) equivalent of ``(?:\\s*\\[(?:#|§|@|(?:agy|gemini|claude|codex):)[^\\]]*\\])+\\s*$``."""
    end = len(text)
    while end > 0 and text[end - 1].isspace():
        end -= 1
    changed = False
    while end > 0 and text[end - 1] == "]":
        rb = end - 1
        seg_start = text.rfind("]", 0, rb) + 1
        lb = -1
        cur = text.find("[", seg_start, rb)
        while cur != -1:
            if _TRAILING_TAG_HEAD_RE.match(text, cur + 1, rb) is not None:
                lb = cur
                break
            cur = text.find("[", cur + 1, rb)
        if lb < 0:
            break
        end = lb
        while end > 0 and text[end - 1].isspace():
            end -= 1
        changed = True
    return text[:end] if changed else text


def _strip_term_dim_tail(text: str) -> str:
    """Linear-time equivalent of ``(?:\\s*[—–]\\s*|\\s+-\\s+|\\s+)\\d+\\s*[×x]\\s*\\d+\\s*$``."""
    i = len(text)
    while i > 0 and text[i - 1].isspace():
        i -= 1
    if i == 0 or not text[i - 1].isdecimal():
        return text
    while i > 0 and text[i - 1].isdecimal():
        i -= 1
    while i > 0 and text[i - 1].isspace():
        i -= 1
    if i == 0 or text[i - 1] not in ("×", "x"):
        return text
    i -= 1
    while i > 0 and text[i - 1].isspace():
        i -= 1
    if i == 0 or not text[i - 1].isdecimal():
        return text
    while i > 0 and text[i - 1].isdecimal():
        i -= 1
    after_sep = i
    ws_right = i
    while ws_right > 0 and text[ws_right - 1].isspace():
        ws_right -= 1
    if ws_right > 0 and text[ws_right - 1] in ("—", "–"):
        j = ws_right - 1
        while j > 0 and text[j - 1].isspace():
            j -= 1
        return text[:j]
    if ws_right < after_sep and ws_right > 0 and text[ws_right - 1] == "-":
        j = ws_right - 1
        ws_left_end = j
        while j > 0 and text[j - 1].isspace():
            j -= 1
        if j < ws_left_end:
            return text[:j]
    if ws_right < after_sep:
        return text[:ws_right]
    return text


def strip_window_title_prefixes(window_title: str) -> str:
    """Strip leading tab counters (e.g. ``[1/2]``) and Windows elevation prefixes (``Administrator:``, ``管理员:``)."""
    cur = (window_title or "").strip()
    while cur:
        nxt = _TAB_PREFIX_RE.sub("", cur).strip()
        nxt = _ELEVATION_PREFIX_RE.sub("", nxt).strip()
        if nxt == cur:
            break
        cur = nxt
    return cur


def is_explicit_windows_shell_title(window_title: str) -> bool:
    """Return True for managed/native Windows shell prompt titles (e.g. ``pwsh | ...``, ``PS C:\\...``)."""
    body = strip_window_title_prefixes(window_title)
    return bool(body and _EXPLICIT_WIN_SHELL_PROMPT_RE.match(body))


def _starts_with_unc_or_device_prefix(raw: str) -> bool:
    s = (raw or "").strip()
    return (
        len(s) >= 3
        and s[0] in ("/", "\\")
        and s[1] in ("/", "\\")
        and not s[2].isspace()
    )


def is_windows_unc_title(window_title: str) -> bool:
    """Return True when a window title (with optional tab/elevation/shell prefixes) points to a UNC/device path."""
    body = strip_window_title_prefixes(window_title)
    if not body:
        return False
    if _starts_with_unc_or_device_prefix(body):
        return True
    rest = _WIN_SHELL_TAG_PREFIX_RE.sub("", body, count=1).strip()
    return bool(rest and rest != body and _starts_with_unc_or_device_prefix(rest))

# Standard prompt: `user@host: ~/path` or `user@host:/srv/app`
_USER_HOST_COLON_RE = re.compile(
    r"^(?P<user>[A-Za-z0-9._+-]+)@(?P<host>[A-Za-z0-9_][A-Za-z0-9._-]{0,127})\s*:\s*(?P<cwd>~(?:[/\\].*)?|/.*|[A-Za-z]:[/\\].*)$"
)
# RHEL/CentOS prompt: `[user@host dir]$` or `[user@host ~/dir]#`
_BRACKET_PROMPT_RE = re.compile(
    r"^\[(?P<user>[A-Za-z0-9._+-]+)@(?P<host>[A-Za-z0-9_][A-Za-z0-9._-]{0,127})\s+(?P<cwd>[^\]]+)\][$#%]?\s*$"
)
# Dedicated client title: `ubuntu@devbox - PuTTY` or `devbox - PuTTY`
_PUTTY_STYLE_TITLE_RE = re.compile(
    r"^(?:[A-Za-z0-9._+-]+@)?(?P<host>[A-Za-z0-9_][A-Za-z0-9._-]{0,127})\s+[-—–]\s+"
    r"(?:PuTTY|KiTTY|MobaXterm|WindTerm|SecureCRT|Xshell|Termius)\b",
    re.IGNORECASE,
)
# Explicit ssh command in title: `ssh devbox`, `ssh -p 2222 user@devbox`, `et user@devbox`, `C:\Program Files\OpenSSH\ssh.exe user@devbox`
_SSH_CMD_TITLE_RE = re.compile(
    r'^(?:Administrator:\s+|管理员:\s*)?(?P<q>")?(?P<prefix>(?=[A-Za-z]:[/\\])[A-Za-z]:[/\\](?:[^/\\:*?"<>|\r\n]+[/\\])*|/?(?:[^\s/\\"]+[/\\])*)'
    r'(?P<bin>ssh(?:\.exe)?|autossh|mosh(?:-client)?|slogin|et)(?(q)")(?P<rest>(?:\s+.*)?)$',
    re.IGNORECASE,
)
# Hook/TUI middle-dot cwd: only inspect the first segment after the first `·`.
# Matches legacy/custom full-path titles (`claude · ~/repos/foo [#id8] [@devbox]`,
# `claude [#id8] · ~/repos/foo [@devbox]`) and home/root basenames (`~` or `/`); current
# hooks emit basename-only `<repo>` segments (relying on the `[#id8]` token for routing),
# and free-text titles after the second `·` (e.g. `demo · /rename 失效`) are never matched.
_MIDDOT_CWD_RE = re.compile(
    r"^[^·\r\n]*·\s*(?P<cwd>~(?:/[^\r\n\[·]*)?(?=$|[\s\[·])|/[^\r\n\[·]*)"
)


class _WindowAdapter:
    __slots__ = ("process", "bundle_id", "title", "document")

    def __init__(self, process: str, bundle_id: str, title: str, document: str = "") -> None:
        self.process = process
        self.bundle_id = bundle_id
        self.title = title
        self.document = document


@dataclass(frozen=True)
class RemoteForegroundInfo:
    is_remote: bool
    host_candidate: str = ""
    cwd_hint: str = ""
    effective_title: str = ""
    ambiguous_host: bool = False
    ide_remote_only: bool = False
    reason: str = ""


def collect_local_hostnames(
    env: Mapping[str, str] | None = None,
    *,
    extra: Iterable[str] | None = None,
    include_synthetic_defaults: bool = False,
    include_mac_placeholder: bool = False,
    configured_remote_names: Collection[str] = (),
) -> frozenset[str]:
    """Build lowercase set of hostnames belonging to the local machine."""
    names: set[str] = {"localhost", "localhost.localdomain", "127.0.0.1", "::1"}
    src_env = os.environ if env is None else env
    raw_candidates: list[str] = []
    if hasattr(os, "uname"):
        try:
            raw_candidates.append(os.uname().nodename)
        except OSError:
            pass
    try:
        raw_candidates.append(socket.gethostname())
    except OSError:
        pass
    for k in ("HOSTNAME", "COMPUTERNAME"):
        val = (src_env.get(k) or "").strip()
        if val:
            raw_candidates.append(val)
    if extra is not None:
        raw_candidates.extend(extra)

    for raw in raw_candidates:
        clean = (raw or "").strip().lower().rstrip(".")
        if clean:
            names.add(clean)
            short = clean.split(".", 1)[0]
            if short:
                names.add(short)
            if clean.endswith(".local"):
                names.add(clean[:-6])

    remote_low = {r.strip().lower() for r in configured_remote_names if r}
    if include_synthetic_defaults:
        if "host" not in remote_low:
            names.add("host")
        if include_mac_placeholder and "mac" not in remote_low:
            names.add("mac")
    return frozenset(names - remote_low)


def parse_window_host_tag(window_title: str) -> tuple[str | None, bool, bool]:
    """Extract ``[@<host_tag>]`` from ``window_title``.

    Returns ``(host_tag_low, is_ambiguous, has_malformed_bracket_at)``.
    Any ``[@`` occurrence that is not a complete, well-formed ``[@host]`` tag
    (including empty ``[@]``, truncated/unclosed ``[@host``, or trailing
    unclosed tags after a valid tag) fails closed as malformed.
    """
    if not window_title or "[@" not in window_title:
        return None, False, False
    first_tag: str | None = None
    valid_tags: set[str] = set()
    has_malformed = False
    for start_m in _BRACKET_AT_START_RE.finditer(window_title):
        tag_m = _HOST_TAG_RE.match(window_title, start_m.start())
        if tag_m is None:
            has_malformed = True
            continue
        tag = tag_m.group(1).strip().lower().rstrip(".")
        if tag not in valid_tags:
            valid_tags.add(tag)
            if first_tag is None:
                first_tag = tag
    if has_malformed:
        return None, bool(valid_tags), True
    if len(valid_tags) > 1:
        return None, True, False
    return first_tag, False, False


def strip_host_tags_from_title(window_title: str) -> str:
    """Linear-time single-pass equivalent of ``re.sub(r'\\s*\\[@[^\\]]*\\]', '', window_title).strip()``."""
    if not window_title:
        return ""
    if "[@" not in window_title:
        return window_title.strip()
    parts: list[str] = []
    pos = 0
    while True:
        lb = window_title.find("[@", pos)
        if lb == -1:
            parts.append(window_title[pos:])
            break
        rb = window_title.find("]", lb + 2)
        if rb == -1:
            parts.append(window_title[pos:])
            break
        cut = lb
        while cut > pos and window_title[cut - 1].isspace():
            cut -= 1
        parts.append(window_title[pos:cut])
        pos = rb + 1
    return "".join(parts).strip()


def _extract_et_target_from_argv(argv: Sequence[str]) -> tuple[str, bool]:
    """Parse Eternal Terminal (``et``) ``argv``; return ``(host_only_low, is_interactive_session)``."""
    i = 1
    n = len(argv)
    dest = ""
    host_from_flag = ""
    remote_args: list[str] = []
    saw_batch_yes = False
    saw_no_term = False

    while i < n:
        tok = argv[i]
        if tok == "--":
            if i + 1 < n:
                dest = argv[i + 1]
                remote_args = list(argv[i + 2 :])
            break
        if tok.startswith("--") and len(tok) > 2:
            if "=" in tok:
                opt_name, opt_val = tok.split("=", 1)
                opt_low = opt_name.lower()
                if opt_low in _ET_NON_INTERACTIVE_FLAGS:
                    return "", False
                if opt_low == "--host" and opt_val.strip():
                    host_from_flag = opt_val.strip()
                elif opt_low == "--ssh-option" and opt_val.strip().lower() == "batchmode=yes":
                    saw_batch_yes = True
                i += 1
                continue
            opt_low = tok.lower()
            if opt_low in _ET_NON_INTERACTIVE_FLAGS:
                return "", False
            if opt_low in _ET_LONG_ARG_FLAGS:
                if i + 1 < n:
                    val = argv[i + 1].strip()
                    if opt_low == "--host" and val:
                        host_from_flag = val
                    elif opt_low == "--ssh-option" and val.lower() == "batchmode=yes":
                        saw_batch_yes = True
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            if tok in ("-h", "-?"):
                return "", False
            if tok == "-o" and i + 1 < n:
                if argv[i + 1].strip().lower() == "batchmode=yes":
                    saw_batch_yes = True
                i += 2
                continue
            if tok.startswith("-o"):
                if tok[2:].strip().lower() == "batchmode=yes":
                    saw_batch_yes = True
                i += 1
                continue
            flags_str = tok[1:]
            consumed_next = False
            for idx_f, ch in enumerate(flags_str):
                if ch == "h":
                    return "", False
                if ch == "N":
                    saw_no_term = True
                if ch in _ET_SHORT_ARG_FLAGS:
                    if idx_f == len(flags_str) - 1:
                        i += 2
                        consumed_next = True
                    break
            if not consumed_next:
                i += 1
            continue
        dest = tok
        remote_args = list(argv[i + 1 :])
        break

    if saw_batch_yes or saw_no_term:
        return "", False
    if remote_args:
        first_rcmd = os.path.basename(remote_args[0].strip("'\"")).lower()
        if first_rcmd in _NON_INTERACTIVE_SSH_CMDS or (
            first_rcmd.startswith("python") and len(remote_args) >= 2 and remote_args[1] == "-"
        ):
            return "", False
    clean_dest = (dest or host_from_flag or "").strip()
    if "@" in clean_dest:
        clean_dest = clean_dest.rsplit("@", 1)[-1]
    if clean_dest.count(":") == 1:
        host_part, port_part = clean_dest.rsplit(":", 1)
        if host_part and port_part.isdigit():
            clean_dest = host_part
    clean_dest = clean_dest.strip().lower().rstrip(".")
    if not clean_dest or clean_dest.startswith("-"):
        return "", True
    return clean_dest, True


def extract_ssh_target_from_argv(argv: Sequence[str]) -> tuple[str, bool]:
    """Parse ``ssh`` command ``argv``; return ``(host_only_low, is_interactive_session)``.

    Returns ``("", False)`` for background git/scp/BatchMode helper invocations.
    """
    if not argv:
        return "", False
    a0 = os.path.basename(argv[0].replace("\\", "/")).lstrip("-").lower()
    if a0 == "et":
        return _extract_et_target_from_argv(argv)
    if a0 not in _SSH_CLIENT_BINS and not a0.startswith("ssh"):
        return "", False

    i = 1
    n = len(argv)
    dest = ""
    remote_args: list[str] = []
    saw_batch_yes = False
    saw_no_cmd = False

    while i < n:
        tok = argv[i]
        if not dest:
            if tok == "--":
                if i + 1 < n:
                    dest = argv[i + 1]
                    remote_args = list(argv[i + 2 :])
                break
            if tok.startswith("-") and len(tok) > 1:
                if tok == "-o" and i + 1 < n:
                    opt_v = argv[i + 1].strip().lower()
                    if opt_v == "batchmode=yes":
                        saw_batch_yes = True
                    i += 2
                    continue
                if tok.startswith("-o"):
                    if tok[2:].strip().lower() == "batchmode=yes":
                        saw_batch_yes = True
                    i += 1
                    continue
                # Combined or single short flags
                flags_str = tok[1:]
                consumed_next = False
                for idx_f, ch in enumerate(flags_str):
                    if ch == "N" or ch == "W":
                        if ch == "N":
                            saw_no_cmd = True
                        if ch == "W":
                            return "", False
                    if ch in _SSH_ARG_FLAGS:
                        if idx_f == len(flags_str) - 1:
                            i += 2
                            consumed_next = True
                        break
                if not consumed_next:
                    i += 1
                continue
            dest = tok
            remote_args = list(argv[i + 1 :])
            break
        i += 1

    if saw_batch_yes or saw_no_cmd:
        return "", False
    if remote_args:
        first_rcmd = os.path.basename(remote_args[0].strip("'\"")).lower()
        if first_rcmd in _NON_INTERACTIVE_SSH_CMDS or (
            first_rcmd.startswith("python") and len(remote_args) >= 2 and remote_args[1] == "-"
        ):
            return "", False

    clean_dest = (dest or "").strip()
    if clean_dest.lower().startswith("ssh://"):
        clean_dest = clean_dest[6:].split("/", 1)[0]
        if ":" in clean_dest:
            clean_dest = clean_dest.rsplit(":", 1)[0]
    if "@" in clean_dest:
        clean_dest = clean_dest.rsplit("@", 1)[-1]
    clean_dest = clean_dest.strip().lower().rstrip(".")
    if not clean_dest or clean_dest.startswith("-"):
        return "", True
    return clean_dest, True


def _clean_extracted_cwd(raw_cwd: str) -> str:
    s = _strip_trailing_tags((raw_cwd or "").strip())
    s = _strip_term_dim_tail(s).strip()
    return s


def _parse_title_remote_hints(
    window_title: str, local_hostnames: Collection[str]
) -> tuple[bool, str, str]:
    """Inspect ``window_title`` for ``user@host:cwd`` or ``ssh ...`` signatures.

    Returns ``(is_remote, host_candidate, cwd_hint)``.
    """
    raw = strip_managed_hook_session_title(window_title)
    if not raw:
        return False, "", ""

    body = strip_window_title_prefixes(raw)
    # Unwrap quoted tmux set-titles format e.g. `0:0.0 "dev@devbox: ~/repo"`
    if '"' in body and body.endswith('"'):
        qpos = body.find('"')
        if 0 <= qpos < len(body) - 2:
            inner = body[qpos + 1 : -1].strip()
            if inner:
                body = strip_window_title_prefixes(inner)

    body_no_tags = _strip_term_dim_tail(_strip_trailing_tags(body)).strip()

    # 1. `ssh ...` command in window title
    m_ssh = _SSH_CMD_TITLE_RE.match(body_no_tags)
    if m_ssh:
        rest = (m_ssh.group("rest") or "").strip()
        if not rest:
            if m_ssh.group("prefix"):
                return False, "", ""
            return True, "", ""
        tokens = [m_ssh.group("bin"), *rest.split()]
        host_cand, is_inter = extract_ssh_target_from_argv(tokens)
        if not is_inter:
            return False, "", ""
        if host_cand and host_cand in local_hostnames:
            return False, "", ""
        return True, host_cand, ""

    if body_no_tags.lower() == "openssh ssh client":
        return True, "", ""

    # 2. `user@host: ~/path`
    m_uh = _USER_HOST_COLON_RE.match(body_no_tags)
    if m_uh:
        h_low = m_uh.group("host").strip().lower().rstrip(".")
        cwd_part = _clean_extracted_cwd(m_uh.group("cwd"))
        if h_low in local_hostnames:
            return False, "", cwd_part
        return True, h_low, cwd_part

    # 3. `[user@host dir]$`
    m_br = _BRACKET_PROMPT_RE.match(body_no_tags)
    if m_br:
        h_low = m_br.group("host").strip().lower().rstrip(".")
        raw_dir = _clean_extracted_cwd(m_br.group("cwd"))
        cwd_part = raw_dir if (raw_dir == "~" or raw_dir.startswith(("~/", "/"))) else ""
        if h_low in local_hostnames:
            return False, "", cwd_part
        return True, h_low, cwd_part

    # 4. `ubuntu@devbox - PuTTY`
    m_pt = _PUTTY_STYLE_TITLE_RE.match(body_no_tags)
    if m_pt:
        h_low = m_pt.group("host").strip().lower().rstrip(".")
        if h_low not in local_hostnames:
            return True, h_low, ""

    return False, "", ""


_WIN_SHELL_DRIVE_TITLE_RE = re.compile(
    r"^(?:PS\s+)?(?P<cwd>[A-Za-z]:[/\\][^\x00-\x1f\x7f-\x9f]*)$",
    re.IGNORECASE,
)
_WIN_SHELL_PREFIXED_CWD_RE = re.compile(
    r"^(?:pwsh|powershell|cmd)\s*[·|]\s*"
    r"(?P<cwd>(?:~(?:[/\\][^\x00-\x1f\x7f-\x9f]*)?|[A-Za-z]:[/\\][^\x00-\x1f\x7f-\x9f]*))$",
    re.IGNORECASE,
)


def _strip_win_shell_prompt_gt(text: str) -> str:
    if text.endswith(">"):
        return text.rstrip(">").rstrip()
    return text


def extract_local_prompt_cwd(
    window_title: str,
    local_hostnames: Collection[str],
    *,
    allow_windows_shell: bool = False,
) -> str | None:
    """When ``window_title`` is an explicit local shell prompt (e.g. ``dev@MyPC: ~``), return its path."""
    raw = (window_title or "").strip()
    if not raw:
        return None
    prefixed = strip_window_title_prefixes(raw)
    body = _strip_term_dim_tail(_strip_trailing_tags(prefixed)).strip()
    m_uh = _USER_HOST_COLON_RE.match(body)
    if m_uh:
        h_low = m_uh.group("host").strip().lower().rstrip(".")
        if h_low in local_hostnames:
            return _clean_extracted_cwd(m_uh.group("cwd"))
    if allow_windows_shell:
        win_body = _strip_win_shell_prompt_gt(prefixed)
        m_win = _WIN_SHELL_PREFIXED_CWD_RE.match(win_body) or _WIN_SHELL_DRIVE_TITLE_RE.match(win_body)
        if m_win:
            cand = (m_win.group("cwd") or "").strip()
            if (
                cand
                and not cand.startswith(("\\\\", "//", "/\\", "\\/"))
                and "\u2026" not in cand
                and ".../" not in cand
                and "...\\" not in cand
                and not cand.startswith("...")
            ):
                return cand
    return None


_STANDALONE_TRAILING_HOST_TAG_RE = re.compile(r"\s\[@[^\]]*(?:\]\s*)?$")
_WIN_DRIVE_IN_TITLE_RE = re.compile(r"[A-Za-z]:[/\\]")


def _should_skip_win_shell_host_tag(
    title: str, *, window_process: str, is_macos: bool | None
) -> bool:
    """Skip [@host] parsing only for local Windows shell prompts where [@...] sits inside a path segment."""
    if not is_explicit_windows_shell_title(title):
        return False
    if _STANDALONE_TRAILING_HOST_TAG_RE.search(title):
        return False
    proc_low = (window_process or "").strip().lower()
    is_win_proc = proc_low.endswith(".exe") or (bool(proc_low) and is_windows_terminal_process(proc_low))
    if is_macos is True and not is_win_proc:
        return False
    return is_win_proc or bool(_WIN_DRIVE_IN_TITLE_RE.search(title))


def detect_remote_foreground(
    window_title: str = "",
    *,
    window_process: str = "",
    bundle_id: str = "",
    document: str = "",
    local_hostnames: Collection[str] = (),
    ssh_proc_host: str | None = None,
    pane_title_override: str = "",
    is_macos: bool | None = None,
) -> RemoteForegroundInfo:
    """Evaluate Phase 0 Remote Veto & target host extraction from foreground window signals."""
    win_obj = _WindowAdapter(window_process, bundle_id, window_title, document)

    # 1. Remote IDE window ([SSH: host], vscode-remote://ssh-remote+..., Codespaces, Tunnel)
    if is_remote_ide_window(win_obj):
        m_ide = _SSH_IDE_HOST_RE.search(window_title or "")
        ide_host = m_ide.group(1).strip().lower().rstrip(".") if m_ide else ""
        return RemoteForegroundInfo(
            is_remote=True,
            host_candidate=ide_host,
            ide_remote_only=True,
            reason="remote_ide",
        )

    eff_title = (pane_title_override or window_title or "").strip()

    # 2. Explicit [@host_tag] in title (or pane_title) — skip only for local Windows shell prompt paths
    #    like `pwsh | C:/work/[@prodbox]`, without suppressing non-Windows or standalone trailing [@host].
    if _should_skip_win_shell_host_tag(eff_title, window_process=window_process, is_macos=is_macos):
        host_tag, tag_ambig, tag_malformed = "", False, False
    else:
        host_tag, tag_ambig, tag_malformed = parse_window_host_tag(eff_title)
    if (
        not host_tag
        and not tag_ambig
        and not tag_malformed
        and pane_title_override
        and window_title
        and not _should_skip_win_shell_host_tag(window_title, window_process=window_process, is_macos=is_macos)
    ):
        host_tag, tag_ambig, tag_malformed = parse_window_host_tag(window_title)

    if tag_malformed or tag_ambig:
        return RemoteForegroundInfo(
            is_remote=True,
            ambiguous_host=True,
            effective_title=strip_host_tags_from_title(eff_title),
            reason="invalid_or_ambiguous_host_tag",
        )

    is_title_rem, title_host, title_cwd = _parse_title_remote_hints(eff_title, local_hostnames)
    if not title_cwd:
        m_mid = _MIDDOT_CWD_RE.match(strip_host_tags_from_title(eff_title))
        if m_mid:
            title_cwd = _clean_extracted_cwd(m_mid.group("cwd"))

    if host_tag:
        if host_tag not in local_hostnames:
            return RemoteForegroundInfo(
                is_remote=True,
                host_candidate=host_tag,
                cwd_hint=title_cwd,
                effective_title=strip_host_tags_from_title(eff_title),
                reason="host_tag",
            )

    # 3. Local TTY / tmux pane / terminal child running interactive `ssh <dest>`
    if ssh_proc_host is not None:
        eff_h = host_tag if (host_tag and host_tag not in local_hostnames) else (ssh_proc_host or title_host)
        if eff_h in local_hostnames:
            eff_h = ""
        return RemoteForegroundInfo(
            is_remote=True,
            host_candidate=eff_h,
            cwd_hint=title_cwd,
            effective_title=strip_host_tags_from_title(eff_title),
            reason="local_ssh_proc",
        )

    # 4. Window title `user@remote:path` or `ssh ...`
    t_host, t_cwd = title_host, title_cwd
    if not is_title_rem and pane_title_override and window_title:
        is_title_rem, t_host, t_cwd = _parse_title_remote_hints(window_title, local_hostnames)
    if is_title_rem:
        return RemoteForegroundInfo(
            is_remote=True,
            host_candidate=t_host,
            cwd_hint=t_cwd or title_cwd,
            effective_title=strip_host_tags_from_title(eff_title),
            reason="title_ssh",
        )

    # 5. Dedicated SSH client process (PuTTY, Windows KiTTY, MobaXterm, WindTerm, SecureCRT, Xshell, Termius)
    if is_dedicated_ssh_client_window(win_obj, is_macos=is_macos):
        return RemoteForegroundInfo(
            is_remote=True,
            host_candidate=title_host,
            cwd_hint=title_cwd,
            effective_title=strip_host_tags_from_title(eff_title),
            reason="dedicated_ssh_client",
        )

    return RemoteForegroundInfo(is_remote=False)
