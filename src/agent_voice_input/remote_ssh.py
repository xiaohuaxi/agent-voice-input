"""Zero-install SSH remote Linux transport, whitelist enforcement, circuit breaker, and async prefetch."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import unicodedata
import zlib

from . import _os_compat, _remote_probe
from .config import (
    Config,
    RemoteConfig,
    RemoteHostConfig,
    ensure_secure_dir,
    expand_user_path,
    is_hermetic_env,
    redact_secrets,
)

MAX_COMPRESSED_STDOUT_BYTES = 2 * 1024 * 1024
MAX_DECOMPRESSED_STDOUT_BYTES = 2 * 1024 * 1024
MAX_STDERR_BYTES = 4096
PREFETCH_FRESH_TTL_SEC = 15.0
# End-to-end budget: ConnectTimeout (6s) + remote probe total budget (11s) + startup/reply reserve (1s) = 18s.
SSH_PREFETCH_CONNECT_TIMEOUT_SEC = 6
SSH_DEFAULT_CONNECT_TIMEOUT_SEC = SSH_PREFETCH_CONNECT_TIMEOUT_SEC
SSH_MAX_CONNECT_TIMEOUT_SEC = 8
SSH_PROBE_STARTUP_RESERVE_SEC = 1.0
PREFETCH_HARD_TIMEOUT_SEC = 18.0
SSH_PREFETCH_HARD_TIMEOUT_SEC = PREFETCH_HARD_TIMEOUT_SEC
SSH_SERVER_ALIVE_INTERVAL_SEC = 5
SSH_SERVER_ALIVE_COUNT_MAX = 2
SSH_DOCTOR_PING_TIMEOUT_SEC = 10.0

BREAKER_CONN_THRESHOLD = 2
BREAKER_CONN_COOLDOWN_SEC = 60.0
BREAKER_AUTH_COOLDOWN_SEC = 300.0

WSL_SYSTEM32_OPENSSH_Candidates: tuple[str, ...] = (
    "/mnt/c/Windows/System32/OpenSSH/ssh.exe",
    "/mnt/c/Program Files/OpenSSH/ssh.exe",
)

_WIN_DRIVE_SSH_PATH_RE = re.compile(r"^([A-Za-z]):[/\\](.*)$")

_RAW_PROBE_SRC: bytes = Path(__file__).resolve().with_name("_remote_probe.py").read_bytes()
_COMPRESSED_PROBE_B64_ASCII: str = base64.b64encode(zlib.compress(_RAW_PROBE_SRC, 9)).decode("ascii")


@dataclass
class _HostBreakerState:
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    tripped: bool = False
    half_open_in_flight: bool = False
    last_error: str = ""
    last_latency_ms: int = 0


@dataclass
class _PrefetchJob:
    host_name: str
    cache_key: tuple[Any, ...]
    seq_id: int
    started_mono: float
    gen: int = 0
    owns_half_open: bool = False
    applied: bool = False
    done_evt: threading.Event = field(default_factory=threading.Event)
    abort_evt: threading.Event = field(default_factory=threading.Event)
    completed_mono: float = 0.0
    response: dict[str, Any] | None = None
    thread: threading.Thread | None = None


# ---------------------------------------------------------------------------
# SSH binary resolution, safe argv construction, and bounded gzip decoding
# ---------------------------------------------------------------------------


def _native_windows_openssh_candidates(env: Mapping[str, str]) -> tuple[str, ...]:
    """Return standard native Windows OpenSSH ``ssh.exe`` locations in priority order."""
    sys_root = (
        _os_compat.env_lookup_ci(env, "SystemRoot")
        or _os_compat.env_lookup_ci(env, "WINDIR")
        or r"C:\Windows"
    ).strip() or r"C:\Windows"
    prog_files = (
        _os_compat.env_lookup_ci(env, "ProgramFiles") or r"C:\Program Files"
    ).strip() or r"C:\Program Files"
    raw_cands: list[str] = [
        os.path.join(sys_root, "System32", "OpenSSH", "ssh.exe"),
        os.path.join(prog_files, "OpenSSH", "ssh.exe"),
    ]
    prog_files_x86 = (_os_compat.env_lookup_ci(env, "ProgramFiles(x86)") or "").strip()
    if prog_files_x86:
        raw_cands.append(os.path.join(prog_files_x86, "OpenSSH", "ssh.exe"))
    out: list[str] = []
    seen: set[str] = set()
    for cand in raw_cands:
        key = cand.replace("/", "\\").lower()
        if key not in seen:
            seen.add(key)
            out.append(cand)
    return tuple(out)


def resolve_ssh_executable(
    raw_ssh_bin: str = "ssh",
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve ``ssh`` or Windows ``ssh.exe`` safely (native Windows, WSL2, macOS, and Linux)."""
    src_env = os.environ if env is None else env
    s = (raw_ssh_bin or "ssh").strip()
    if not s or s.startswith("-") or any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return None

    hermetic = is_hermetic_env(env)
    raw_path = _os_compat.env_lookup_ci(src_env, "PATH")

    if "/" in s or "\\" in s or s.startswith("~"):
        s_unq = s[1:-1].strip() if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'") else s
        if not s_unq or s_unq.startswith("-"):
            return None
        p = expand_user_path(s_unq, env=src_env)
        if p.is_file() and (os.access(str(p), os.X_OK) or str(p).lower().endswith(".exe")):
            return str(p)
        if _os_compat.is_wsl_or_posix_host() and (m_win := _WIN_DRIVE_SSH_PATH_RE.match(s_unq)):
            rest_posix = m_win.group(2).replace("\\", "/").lstrip("/")
            wsl_cand = Path(f"/mnt/{m_win.group(1).lower()}/{rest_posix}")
            if wsl_cand.is_file():
                return str(wsl_cand)
        return None

    if s.lower() == "ssh.exe":
        if raw_path is not None:
            if raw_path and (found := shutil.which("ssh.exe", path=raw_path)):
                return found
        elif not hermetic:
            if found := shutil.which("ssh.exe"):
                return found
        if not _os_compat.is_wsl_or_posix_host():
            if not hermetic:
                for cand in _native_windows_openssh_candidates(src_env):
                    if os.path.isfile(cand):
                        return cand
            return None
        if not hermetic or bool(src_env.get("WSL_DISTRO_NAME") or src_env.get("WSL_INTEROP")):
            for cand in WSL_SYSTEM32_OPENSSH_Candidates:
                if os.path.isfile(cand):
                    return cand
        return None

    if raw_path is not None:
        if raw_path and (found := shutil.which(s, path=raw_path)):
            return found
        if hermetic:
            return None
    elif not hermetic:
        if found := shutil.which(s):
            return found
    if not hermetic:
        if not _os_compat.is_wsl_or_posix_host():
            if s.lower() == "ssh":
                for cand in _native_windows_openssh_candidates(src_env):
                    if os.path.isfile(cand):
                        return cand
            return None
        for std_p in (
            f"/usr/bin/{s}",
            f"/bin/{s}",
            f"/opt/homebrew/bin/{s}",
            f"/usr/local/bin/{s}",
            f"/opt/local/bin/{s}",
        ):
            if os.path.isfile(std_p) and os.access(std_p, os.X_OK):
                return std_p
    return None


def _resolve_control_socket_pattern(runtime_dir: Path | None) -> str:
    """Return a short POSIX ``ControlPath`` off ``/mnt/`` (must fit 104-byte macOS ``sun_path`` limit)."""
    uid = _os_compat.current_posix_uid()
    if uid is None:
        return ""
    if runtime_dir is not None:
        rt_str = str(runtime_dir)
        if not rt_str.startswith("/mnt/") and len(rt_str) <= 68:
            try:
                ensure_secure_dir(runtime_dir)
                return str(runtime_dir / "cm-%C")
            except Exception:
                pass
    fallback_dir = Path(f"/tmp/avi-ssh-{uid}")
    try:
        ensure_secure_dir(fallback_dir)
        return str(fallback_dir / "cm-%C")
    except Exception:
        return ""


def build_safe_ssh_argv(
    ssh_bin_path: str,
    host_cfg: RemoteHostConfig,
    *,
    runtime_dir: Path | None = None,
    connect_timeout_sec: int = SSH_DEFAULT_CONNECT_TIMEOUT_SEC,
    enable_multiplexing: bool = True,
) -> list[str]:
    """Construct zero-injection ``ssh`` argv ending strictly with ``['--', ssh_target, 'python3', '-']``."""
    target = host_cfg.ssh_target.strip()
    if not target or target.startswith("-") or any(c.isspace() or ord(c) < 0x20 for c in target):
        raise ValueError(f"unsafe ssh_target rejected: {host_cfg.ssh_target!r}")
    if not ssh_bin_path or ssh_bin_path.startswith("-"):
        raise ValueError(f"unsafe ssh_bin rejected: {ssh_bin_path!r}")

    is_win_exe = ssh_bin_path.lower().endswith(".exe") or not _os_compat.is_wsl_or_posix_host()
    mux_args: list[str] = []
    if not is_win_exe:
        if enable_multiplexing:
            ctl_pat = _resolve_control_socket_pattern(runtime_dir)
            if ctl_pat:
                mux_args = [
                    "-o",
                    "ControlMaster=auto",
                    "-o",
                    f"ControlPath={ctl_pat}",
                    "-o",
                    "ControlPersist=10m",
                ]
        else:
            mux_args = [
                "-o",
                "ControlMaster=no",
                "-o",
                "ControlPath=none",
            ]

    eff_conn_to = max(1, min(10, int(connect_timeout_sec)))
    return [
        ssh_bin_path,
        "-T",
        "-x",
        "-a",
        "-o",
        "BatchMode=yes",
        "-o",
        "RequestTTY=no",
        "-o",
        "RemoteCommand=none",
        "-o",
        "PermitLocalCommand=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        f"ConnectTimeout={eff_conn_to}",
        "-o",
        f"ServerAliveInterval={SSH_SERVER_ALIVE_INTERVAL_SEC}",
        "-o",
        f"ServerAliveCountMax={SSH_SERVER_ALIVE_COUNT_MAX}",
        "-o",
        "LogLevel=ERROR",
        *mux_args,
        "--",
        target,
        "python3",
        "-",
    ]


def build_probe_stdin_payload(req_dict: Mapping[str, Any]) -> bytes:
    """Build compact (~15 KB) ASCII-safe zlib-packed ``_remote_probe.py`` + ``REQ`` entrypoint."""
    json_literal = json.dumps(dict(req_dict), ensure_ascii=True, separators=(",", ":"))
    script = (
        "import base64, json, zlib\n"
        f"_REQ = json.loads({json_literal!r})\n"
        f"_SRC = zlib.decompress(base64.b64decode({_COMPRESSED_PROBE_B64_ASCII!r}))\n"
        'exec(compile(_SRC, "_remote_probe.py", "exec"), {"__name__": "__main__", "REQ": _REQ})\n'
    )
    return script.encode("ascii")


def decode_probe_stdout(
    raw_stdout: bytes, *, max_decompressed_bytes: int = MAX_DECOMPRESSED_STDOUT_BYTES
) -> dict[str, Any]:
    """Safely frame-extract and stream-decompress probe response with strict ``2 MiB`` ceiling."""
    if not raw_stdout:
        raise ValueError("empty remote probe output")

    magic = _remote_probe.PROBE_FRAME_MAGIC
    idx = raw_stdout.find(magic)
    if idx >= 0:
        hdr_end = idx + len(magic) + 4
        if len(raw_stdout) < hdr_end:
            raise ValueError("truncated probe frame header")
        (gz_len,) = struct.unpack(">I", raw_stdout[idx + len(magic) : hdr_end])
        if gz_len <= 0 or gz_len > MAX_COMPRESSED_STDOUT_BYTES:
            raise ValueError(f"invalid compressed probe length: {gz_len}")
        if len(raw_stdout) < hdr_end + gz_len:
            raise ValueError("truncated compressed probe payload")
        gz_bytes = raw_stdout[hdr_end : hdr_end + gz_len]
    elif raw_stdout[:2] == b"\x1f\x8b":
        if len(raw_stdout) > MAX_COMPRESSED_STDOUT_BYTES:
            raise ValueError(f"compressed remote probe output too large: {len(raw_stdout)}")
        gz_bytes = raw_stdout
    else:
        raise ValueError("missing probe magic header in stdout")

    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = decomp.decompress(gz_bytes, max_decompressed_bytes + 1)
    if decomp.unconsumed_tail or len(out) > max_decompressed_bytes:
        raise ValueError("remote probe response exceeded 2 MiB decompression cap")
    tail = decomp.flush(max_decompressed_bytes + 1 - len(out))
    out += tail
    if len(out) > max_decompressed_bytes:
        raise ValueError("remote probe response exceeded 2 MiB decompression cap")
    if not decomp.eof:
        raise ValueError("truncated gzip stream in remote probe output")

    parsed = json.loads(out.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("remote probe response must be a JSON object")
    return _validate_probe_response_schema(parsed)


_REMOTE_PROBE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_probe_response_schema(data: dict[str, Any]) -> dict[str, Any]:
    if not bool(data.get("ok")):
        return {"ok": False, "reason": str(data.get("reason") or "failed")[:128]}
    if data.get("pong"):
        return {
            "ok": True,
            "pong": True,
            "python": str(data.get("python") or "")[:32],
            "hostname": str(data.get("hostname") or "")[:128],
        }
    cli = str(data.get("cli") or "").strip().lower()
    if cli not in ("codex", "claude", "agy", "workspace"):
        raise ValueError(f"unexpected remote cli {cli!r}")
    raw_sid = data.get("session_id")
    if not isinstance(raw_sid, str) or len(raw_sid) > 128:
        raise ValueError("invalid remote session_id")
    sid = raw_sid.strip().lower()
    if not sid or not _REMOTE_PROBE_SESSION_ID_RE.match(sid):
        raise ValueError("invalid remote session_id")
    not_mod = bool(data.get("not_modified") or data.get("unchanged"))
    turns_out: list[tuple[str, str]] = []
    prior_turns_out: list[tuple[str, str]] = []
    if not not_mod:
        raw_turns = data.get("turns") or []
        if not isinstance(raw_turns, list) or len(raw_turns) > 5000:
            raise ValueError("invalid remote turns list")
        for item in raw_turns:
            if (
                not isinstance(item, (list, tuple))
                or len(item) != 2
                or item[0] not in ("user", "assistant")
                or not isinstance(item[1], str)
            ):
                raise ValueError("invalid remote turn entry")
            turns_out.append((item[0], item[1]))
        raw_prior = data.get("prior_turns") or []
        if not isinstance(raw_prior, list) or len(raw_prior) > _remote_probe.COLD_START_PRIOR_MAX_TURNS:
            raise ValueError("invalid remote prior_turns list")
        prior_chars = 0
        prior_char_cap = _remote_probe.COLD_START_PRIOR_MAX_CHARS + 5000
        for item in raw_prior:
            if (
                not isinstance(item, (list, tuple))
                or len(item) != 2
                or item[0] not in ("user", "assistant")
                or not isinstance(item[1], str)
            ):
                raise ValueError("invalid remote prior_turn entry")
            prior_chars += len(item[1])
            if prior_chars > prior_char_cap:
                raise ValueError("remote prior_turns exceeds size limit")
            prior_turns_out.append((item[0], item[1]))

    def _has_control_or_line_sep(s: str) -> bool:
        for ch in s:
            o = ord(ch)
            if o < 0x20 or o == 0x7F or o in (0x85, 0x2028, 0x2029):
                return True
            if o >= 0x80 and unicodedata.category(ch) in ("Cc", "Zl", "Zp"):
                return True
        return False

    def _clean_str_list(key: str, cap: int) -> list[str]:
        raw = data.get(key) or []
        if not isinstance(raw, list):
            return []
        out_l: list[str] = []
        for x in raw[:cap]:
            if (
                isinstance(x, str)
                and len(x) <= 128
                and not _has_control_or_line_sep(x)
                and x.strip()
            ):
                out_l.append(x.strip())
        return out_l

    def _clean_repo_files() -> list[str]:
        raw = data.get("repo_files") or []
        if not isinstance(raw, list):
            return []
        out_r: list[str] = []
        seen_low: set[str] = set()
        for x in raw:
            if len(out_r) >= _remote_probe.S1_MAX_FILES:
                break
            if not isinstance(x, str):
                continue
            rel = _remote_probe._validate_s1_rel_path(x)
            if rel and (low := rel.lower()) not in seen_low:
                seen_low.add(low)
                out_r.append(rel)
        return out_r

    def _clean_skill_names() -> list[str]:
        raw = data.get("skill_names") or []
        if not isinstance(raw, list):
            return []
        out_s: list[str] = []
        seen_low: set[str] = set()
        for x in raw:
            if len(out_s) >= _remote_probe.S1_MAX_SKILLS:
                break
            if not isinstance(x, str):
                continue
            s = x.strip()
            if s and _remote_probe._SKILL_NAME_RE.match(s) and (low := s.lower()) not in seen_low:
                seen_low.add(low)
                out_s.append(s)
        return out_s

    evicted_raw = data.get("evicted_chunks", 0)
    comp_raw = data.get("compaction_count", 0)
    raw_v = data.get("v")
    proto_v = (
        int(raw_v)
        if isinstance(raw_v, int) and not isinstance(raw_v, bool) and raw_v > 0
        else 1
    )
    raw_scan_st = str(data.get("prior_scan_status") or "not_requested").strip().lower()
    prior_scan_status = (
        raw_scan_st
        if raw_scan_st in _remote_probe.VALID_PRIOR_SCAN_STATUSES
        else "not_requested"
    )
    raw_files_inc = data.get("files_included")
    files_inc_val: bool | None = raw_files_inc if isinstance(raw_files_inc, bool) else None
    return {
        "ok": True,
        "v": proto_v,
        "not_modified": not_mod,
        "unchanged": not_mod,
        "etag": str(data.get("etag") or "")[:160],
        "cli": cli,
        "session_id": sid,
        "matched_by": str(data.get("matched_by") or "remote")[:64],
        "cwd": str(data.get("cwd") or "").strip()[:512],
        "git_status": str(data.get("git_status") or "")[:8192],
        "git_hotwords": _clean_str_list("git_hotwords", 48),
        "repo_files": _clean_repo_files(),
        "shallow_files": _clean_str_list("shallow_files", 32),
        "skill_names": _clean_skill_names(),
        "files_included": files_inc_val,
        "transcript_incomplete": bool(data.get("transcript_incomplete")),
        "turns": turns_out,
        "prior_turns": prior_turns_out,
        "prior_hotwords": _clean_str_list("prior_hotwords", _remote_probe.COLD_START_PRIOR_MAX_HOTWORDS),
        "prior_scan_status": prior_scan_status,
        "evicted_chunks": int(evicted_raw) if isinstance(evicted_raw, int) and not isinstance(evicted_raw, bool) else 0,
        "compaction_count": int(comp_raw) if isinstance(comp_raw, int) and not isinstance(comp_raw, bool) else 0,
    }


def _is_auth_or_hostkey_failure(stderr_text: str) -> bool:
    low = (stderr_text or "").lower()
    return any(
        phrase in low
        for phrase in (
            "permission denied",
            "host key verification failed",
            "remote host identification has changed",
            "authentication failed",
            "publickey,password",
        )
    )


def _close_pipe_quietly(pipe: Any) -> None:
    if pipe is not None:
        try:
            pipe.close()
        except Exception:
            pass


def _terminate_and_reap_proc(
    target: _os_compat.ChildProcessTree | subprocess.Popen[bytes],
    *,
    terminate_residual: bool = False,
    close_tree: bool = True,
) -> None:
    """Terminate and reap a child process tree without closing stdio pipes (owned by I/O threads)."""
    if isinstance(target, _os_compat.ChildProcessTree):
        tree: _os_compat.ChildProcessTree | None = target
        proc = target.proc
    else:
        tree = None
        proc = target
    try:
        needs_term = proc.poll() is None or (
            terminate_residual
            and (tree.is_alive() if tree is not None else _os_compat.is_process_tree_alive(proc))
        )
        if needs_term:
            if tree is not None:
                tree.terminate(hard=True)
            else:
                _os_compat.ChildProcessTree(proc).terminate(hard=True)
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            if tree is not None:
                tree.terminate(hard=True)
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
    finally:
        if close_tree and tree is not None:
            tree.close()


def _write_pipe_and_close(pipe: Any, data: bytes) -> None:
    try:
        pipe.write(data)
        pipe.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        _close_pipe_quietly(pipe)


def _read_pipe_bounded(pipe: Any, sink: bytearray, max_bytes: int) -> None:
    try:
        fd = pipe.fileno()
        while True:
            chunk = os.read(fd, 16384)
            if not chunk:
                break
            rem = max_bytes + 1 - len(sink)
            if rem > 0:
                sink.extend(chunk[:rem])
    except (OSError, ValueError):
        pass
    finally:
        _close_pipe_quietly(pipe)


# ---------------------------------------------------------------------------
# Stateful RemoteSshManager (Circuit Breaker + Async Prefetch + Zero-Leak Close)
# ---------------------------------------------------------------------------


class RemoteSshManager:
    """Thread-safe manager for SSH remote context fetching, prefetching, and per-host circuit breaking."""

    def __init__(
        self,
        remote_cfg: RemoteConfig,
        *,
        env: Mapping[str, str] | None = None,
        runtime_dir: Path | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        hard_timeout_sec: float = PREFETCH_HARD_TIMEOUT_SEC,
        enable_multiplexing: bool = True,
    ) -> None:
        self.remote_cfg = remote_cfg
        self.env = os.environ if env is None else env
        self.runtime_dir = runtime_dir
        self.clock_fn = clock_fn
        self.hard_timeout_sec = max(0.2, float(hard_timeout_sec))
        self.enable_multiplexing = enable_multiplexing
        self._lock = threading.RLock()
        self._closed = False
        self._breakers: dict[str, _HostBreakerState] = {}
        self._inflight: dict[str, _PrefetchJob] = {}
        self._completed: dict[str, _PrefetchJob] = {}
        self._host_gen: dict[str, int] = {}
        self._host_latest_seq: dict[str, int] = {}
        self._cancelled_seqs: set[int] = set()
        self._active_procs: set[_os_compat.ChildProcessTree] = set()
        self._bg_threads: set[threading.Thread] = set()

    def update_config(self, remote_cfg: RemoteConfig, *, runtime_dir: Path | None = None) -> None:
        with self._lock:
            self.remote_cfg = remote_cfg
            if runtime_dir is not None:
                self.runtime_dir = runtime_dir

    def breaker_snapshot(self) -> dict[str, dict[str, Any]]:
        now = self.clock_fn()
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for name, st in self._breakers.items():
                rem = max(0.0, st.cooldown_until - now)
                out[name] = {
                    "open": rem > 0.0,
                    "tripped": st.tripped,
                    "consecutive_failures": st.consecutive_failures,
                    "cooldown_remaining_sec": round(rem, 1),
                    "last_error": st.last_error,
                    "last_latency_ms": st.last_latency_ms,
                }
            return out

    def _can_attempt_locked(self, host_name: str, *, allow_half_open: bool) -> tuple[bool, bool]:
        if self._closed:
            return False, False
        st = self._breakers.get(host_name)
        if st is None:
            return True, False
        now = self.clock_fn()
        if now < st.cooldown_until:
            return False, False
        if st.tripped:
            if not allow_half_open or st.half_open_in_flight:
                return False, False
            st.half_open_in_flight = True
            return True, True
        return True, False

    def _record_success_locked(self, host_name: str, latency_ms: int) -> None:
        st = self._breakers.setdefault(host_name, _HostBreakerState())
        st.consecutive_failures = 0
        st.cooldown_until = 0.0
        st.tripped = False
        st.half_open_in_flight = False
        st.last_error = ""
        st.last_latency_ms = latency_ms

    def _record_failure_locked(
        self, host_name: str, err_msg: str, *, is_auth: bool, latency_ms: int
    ) -> None:
        st = self._breakers.setdefault(host_name, _HostBreakerState())
        was_tripped = st.tripped
        st.half_open_in_flight = False
        st.consecutive_failures += 1
        st.last_error = redact_secrets(err_msg, self.env)[:200]
        st.last_latency_ms = latency_ms
        now = self.clock_fn()
        if is_auth:
            st.tripped = True
            st.cooldown_until = now + BREAKER_AUTH_COOLDOWN_SEC
        elif was_tripped or st.consecutive_failures >= BREAKER_CONN_THRESHOLD:
            st.tripped = True
            st.cooldown_until = now + BREAKER_CONN_COOLDOWN_SEC

    def _clear_half_open_on_abort_locked(self, host_name: str) -> None:
        st = self._breakers.get(host_name)
        if st is not None:
            st.half_open_in_flight = False

    def _run_ssh_probe_once(
        self,
        host_cfg: RemoteHostConfig,
        req_dict: Mapping[str, Any],
        *,
        abort_evt: threading.Event | None = None,
        timeout_sec: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, bool, bool]:
        """Return ``(parsed_resp, error_msg, is_auth_error, was_aborted)``."""
        raw_sbin = host_cfg.ssh_bin or self.remote_cfg.ssh_bin or "ssh"
        ssh_exe = resolve_ssh_executable(raw_sbin, env=self.env)
        if not ssh_exe:
            return None, f"ssh binary not found: {raw_sbin}", False, False

        eff_timeout = max(0.15, float(timeout_sec if timeout_sec is not None else self.hard_timeout_sec))
        conn_to = max(1, min(SSH_PREFETCH_CONNECT_TIMEOUT_SEC, int(eff_timeout)))
        argv = build_safe_ssh_argv(
            ssh_exe,
            host_cfg,
            runtime_dir=self.runtime_dir,
            connect_timeout_sec=conn_to,
            enable_multiplexing=self.enable_multiplexing,
        )
        stdin_bytes = build_probe_stdin_payload(req_dict)

        child_env = dict(self.env)
        child_env.setdefault("LC_ALL", "C.UTF-8")

        stdin_pipe = None
        stdout_pipe = None
        stderr_pipe = None
        with self._lock:
            if self._closed or (abort_evt is not None and abort_evt.is_set()):
                return None, "aborted", False, True
            try:
                tree = _os_compat.spawn_process_tree(
                    argv,
                    popen_fn=subprocess.Popen,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=child_env,
                )
            except OSError as exc:
                return None, f"failed to spawn ssh: {exc}", False, False
            proc = tree.proc
            stdin_pipe, proc.stdin = proc.stdin, None
            stdout_pipe, proc.stdout = proc.stdout, None
            stderr_pipe, proc.stderr = proc.stderr, None
            self._active_procs.add(tree)

        out_buf = bytearray()
        err_buf = bytearray()
        t_in: threading.Thread | None = None
        t_out: threading.Thread | None = None
        t_err: threading.Thread | None = None
        clean_success = False

        try:
            assert stdin_pipe is not None and stdout_pipe is not None and stderr_pipe is not None
            t_in = threading.Thread(
                target=_write_pipe_and_close,
                args=(stdin_pipe, stdin_bytes),
                daemon=True,
            )
            t_out = threading.Thread(
                target=_read_pipe_bounded,
                args=(stdout_pipe, out_buf, MAX_COMPRESSED_STDOUT_BYTES),
                daemon=True,
            )
            t_err = threading.Thread(
                target=_read_pipe_bounded,
                args=(stderr_pipe, err_buf, MAX_STDERR_BYTES),
                daemon=True,
            )
            t_in.start()
            stdin_pipe = None
            t_out.start()
            stdout_pipe = None
            t_err.start()
            stderr_pipe = None

            deadline = time.monotonic() + eff_timeout
            while proc.poll() is None:
                if self._closed or (abort_evt is not None and abort_evt.is_set()):
                    return None, "aborted", False, True
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return None, f"ssh probe timed out after {int(eff_timeout * 1000)}ms", False, False
                if abort_evt is not None:
                    if abort_evt.wait(timeout=min(0.02, rem)):
                        continue
                else:
                    time.sleep(min(0.02, rem))

            t_in.join(timeout=0.5)
            t_out.join(timeout=0.5)
            t_err.join(timeout=0.5)
            rc = proc.returncode
            stderr_txt = bytes(err_buf).decode("utf-8", errors="replace").strip()
            if rc != 0:
                is_auth = _is_auth_or_hostkey_failure(stderr_txt)
                return None, (stderr_txt or f"ssh exited with code {rc}"), is_auth, False

            clean_success = not any(th.is_alive() for th in (t_in, t_out, t_err))
            try:
                decoded = decode_probe_stdout(bytes(out_buf))
            except Exception as dec_exc:
                return None, f"invalid remote probe payload: {dec_exc}", False, False
            return decoded, "", False, False
        finally:
            for unstarted_pipe in (stdin_pipe, stdout_pipe, stderr_pipe):
                _close_pipe_quietly(unstarted_pipe)
            with self._lock:
                self._active_procs.discard(tree)
            io_threads = (t_in, t_out, t_err)
            try:
                io_alive = any(th is not None and th.is_alive() for th in io_threads)
                # Preserve same-pgrp ControlPersist/ProxyCommand/ProxyJump helpers on clean rc==0 exit
                # where I/O threads drained; otherwise reap any surviving process group so blocked readers observe EOF and close pipes.
                _terminate_and_reap_proc(
                    tree,
                    terminate_residual=(not clean_success or io_alive),
                    close_tree=False,
                )
                for io_thread in io_threads:
                    if io_thread is not None and io_thread.is_alive():
                        io_thread.join(timeout=0.5)
            finally:
                tree.close()

    def spawn_async_task(self, fn: Callable[[], None], *, seq_id: int = 0) -> bool:
        """Run a short-lived preflight/routing task off the hotkey trigger lock."""
        with self._lock:
            if self._closed or (seq_id > 0 and seq_id in self._cancelled_seqs):
                return False

            def _runner() -> None:
                try:
                    with self._lock:
                        if self._closed or (seq_id > 0 and seq_id in self._cancelled_seqs):
                            return
                    fn()
                except Exception:
                    pass
                finally:
                    with self._lock:
                        self._bg_threads.discard(threading.current_thread())

            th = threading.Thread(target=_runner, name="avi-ssh-dispatch", daemon=True)
            self._bg_threads = {t for t in self._bg_threads if t.is_alive()}
            self._bg_threads.add(th)
            try:
                th.start()
            except BaseException:
                self._bg_threads.discard(th)
                raise
            return True

    def _start_or_join_job(
        self,
        host_cfg: RemoteHostConfig,
        req_dict: Mapping[str, Any],
        *,
        cache_key: tuple[Any, ...],
        seq_id: int | None = 0,
        allow_half_open: bool = True,
        on_result: Callable[[RemoteHostConfig, dict[str, Any]], None] | None = None,
    ) -> _PrefetchJob | None:
        eff_seq = seq_id if (seq_id is not None and seq_id > 0) else 0
        with self._lock:
            if self._closed or (eff_seq > 0 and eff_seq in self._cancelled_seqs):
                return None
            if eff_seq > 0 and self._host_latest_seq.get(host_cfg.name, 0) > eff_seq:
                return None
            existing = self._inflight.get(host_cfg.name)
            active_existing = (
                existing
                if (
                    existing is not None
                    and not existing.done_evt.is_set()
                    and not existing.abort_evt.is_set()
                )
                else None
            )
            if active_existing is not None and active_existing.cache_key == cache_key:
                if eff_seq > 0:
                    active_existing.seq_id = eff_seq
                    if eff_seq > self._host_latest_seq.get(host_cfg.name, 0):
                        self._host_latest_seq[host_cfg.name] = eff_seq
                return active_existing

            if active_existing is not None and active_existing.owns_half_open:
                if not allow_half_open:
                    # Keep the in-flight half-open recovery probe running uninterrupted
                    return None
                active_existing.owns_half_open = False
                active_existing.abort_evt.set()
                self._inflight.pop(host_cfg.name, None)
                can_run, claimed_ho = True, True
            else:
                can_run, claimed_ho = self._can_attempt_locked(
                    host_cfg.name, allow_half_open=allow_half_open
                )
                if not can_run:
                    return None
                if active_existing is not None:
                    active_existing.abort_evt.set()
                    self._inflight.pop(host_cfg.name, None)

            comp_prev = self._completed.get(host_cfg.name)
            if comp_prev is not None and comp_prev.cache_key != cache_key:
                self._completed.pop(host_cfg.name, None)

            gen = self._host_gen.get(host_cfg.name, 0) + 1
            self._host_gen[host_cfg.name] = gen
            if eff_seq > 0 and eff_seq > self._host_latest_seq.get(host_cfg.name, 0):
                self._host_latest_seq[host_cfg.name] = eff_seq
            job = _PrefetchJob(
                host_name=host_cfg.name,
                cache_key=cache_key,
                seq_id=eff_seq,
                started_mono=self.clock_fn(),
                gen=gen,
                owns_half_open=claimed_ho,
            )
            self._inflight[host_cfg.name] = job

            def _worker() -> None:
                t0 = time.monotonic()
                ho_settled = False
                try:
                    resp, err, is_auth, aborted = self._run_ssh_probe_once(
                        host_cfg,
                        req_dict,
                        abort_evt=job.abort_evt,
                        timeout_sec=self.hard_timeout_sec,
                    )
                    lat_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    should_apply = False
                    resp_with_gen: dict[str, Any] | None = None
                    with self._lock:
                        is_stale = (
                            aborted
                            or job.abort_evt.is_set()
                            or self._closed
                            or (job.seq_id > 0 and job.seq_id in self._cancelled_seqs)
                            or job.gen != self._host_gen.get(host_cfg.name, 0)
                        )
                        if is_stale:
                            if job.owns_half_open:
                                self._clear_half_open_on_abort_locked(host_cfg.name)
                                ho_settled = True
                        elif resp is not None:
                            self._record_success_locked(host_cfg.name, lat_ms)
                            ho_settled = True
                            resp_with_gen = {**resp, "_probe_gen": job.gen}
                            job.response = resp_with_gen
                            job.completed_mono = self.clock_fn()
                            should_apply = on_result is not None
                        else:
                            self._record_failure_locked(
                                host_cfg.name, err, is_auth=is_auth, latency_ms=lat_ms
                            )
                            ho_settled = True

                    if should_apply and resp_with_gen is not None and on_result is not None:
                        try:
                            on_result(host_cfg, resp_with_gen)
                            with self._lock:
                                job.applied = True
                        except Exception:
                            pass

                    with self._lock:
                        if (
                            resp is not None
                            and not job.abort_evt.is_set()
                            and not self._closed
                            and not (job.seq_id > 0 and job.seq_id in self._cancelled_seqs)
                            and job.gen == self._host_gen.get(host_cfg.name, 0)
                        ):
                            self._completed[host_cfg.name] = job
                finally:
                    with self._lock:
                        if job.owns_half_open and not ho_settled:
                            self._clear_half_open_on_abort_locked(host_cfg.name)
                        if self._inflight.get(host_cfg.name) is job:
                            self._inflight.pop(host_cfg.name, None)
                        self._bg_threads.discard(threading.current_thread())
                    job.done_evt.set()

            th = threading.Thread(
                target=_worker, name=f"avi-ssh-prefetch-{host_cfg.name}", daemon=True
            )
            job.thread = th
            self._bg_threads = {t for t in self._bg_threads if t.is_alive()}
            self._bg_threads.add(th)
            try:
                th.start()
            except BaseException:
                if job.owns_half_open:
                    self._clear_half_open_on_abort_locked(host_cfg.name)
                if self._inflight.get(host_cfg.name) is job:
                    self._inflight.pop(host_cfg.name, None)
                self._bg_threads.discard(th)
                job.done_evt.set()
                raise
            return job

    def start_prefetch(
        self,
        host_cfg: RemoteHostConfig,
        req_dict: Mapping[str, Any],
        *,
        cache_key: tuple[Any, ...],
        seq_id: int | None = 0,
        on_result: Callable[[RemoteHostConfig, dict[str, Any]], None] | None = None,
    ) -> bool:
        """Start non-blocking background SSH probe during ``start_recording``."""
        return (
            self._start_or_join_job(
                host_cfg,
                req_dict,
                cache_key=cache_key,
                seq_id=seq_id,
                allow_half_open=True,
                on_result=on_result,
            )
            is not None
        )

    def fetch_with_budget(
        self,
        host_cfg: RemoteHostConfig,
        req_dict: Mapping[str, Any],
        *,
        cache_key: tuple[Any, ...],
        budget_ms: int,
        allow_start_if_missing: bool = True,
        allow_half_open: bool = False,
        is_cancelled: Callable[[], bool] | None = None,
        on_result: Callable[[RemoteHostConfig, dict[str, Any]], None] | None = None,
        forbid_superseded_seq: int | None = None,
    ) -> dict[str, Any] | None:
        """Return fresh prefetched response in 0ms, or wait up to ``budget_ms`` without blocking longer."""
        now = self.clock_fn()
        eff_forbid_seq = (
            forbid_superseded_seq
            if (forbid_superseded_seq is not None and forbid_superseded_seq > 0)
            else 0
        )
        job: _PrefetchJob | None = None
        joined_seq = 0
        with self._lock:
            if self._closed:
                return None
            if eff_forbid_seq > 0 and (
                eff_forbid_seq in self._cancelled_seqs
                or self._host_latest_seq.get(host_cfg.name, 0) > eff_forbid_seq
            ):
                return None
            comp = self._completed.get(host_cfg.name)
            if (
                comp is not None
                and comp.cache_key == cache_key
                and comp.response is not None
                and 0.0 <= (now - comp.completed_mono) <= PREFETCH_FRESH_TTL_SEC
            ):
                if eff_forbid_seq > self._host_latest_seq.get(host_cfg.name, 0):
                    self._host_latest_seq[host_cfg.name] = eff_forbid_seq
                self._completed.pop(host_cfg.name, None)
                out_fast = dict(comp.response)
                out_fast["_already_applied"] = comp.applied
                out_fast.setdefault("_probe_gen", comp.gen)
                return out_fast

            inflight = self._inflight.get(host_cfg.name)
            if (
                inflight is not None
                and inflight.cache_key == cache_key
                and not inflight.done_evt.is_set()
                and not inflight.abort_evt.is_set()
            ):
                if eff_forbid_seq > 0:
                    if inflight.seq_id < eff_forbid_seq:
                        inflight.seq_id = eff_forbid_seq
                    if eff_forbid_seq > self._host_latest_seq.get(host_cfg.name, 0):
                        self._host_latest_seq[host_cfg.name] = eff_forbid_seq
                job = inflight
            elif allow_start_if_missing:
                job = self._start_or_join_job(
                    host_cfg,
                    req_dict,
                    cache_key=cache_key,
                    seq_id=eff_forbid_seq,
                    allow_half_open=allow_half_open,
                    on_result=on_result,
                )
            if job is not None:
                joined_seq = job.seq_id

        if job is None:
            return None

        def _job_superseded_locked() -> bool:
            if job.seq_id > joined_seq:
                return True
            return (
                eff_forbid_seq > 0
                and self._host_latest_seq.get(host_cfg.name, 0) > eff_forbid_seq
            )

        eff_wait_sec = max(0.0, float(budget_ms) / 1000.0)
        deadline = time.monotonic() + eff_wait_sec
        while not job.done_evt.is_set():
            if self._closed:
                job.abort_evt.set()
                return None
            if job.abort_evt.is_set():
                return None
            waiter_cancelled = is_cancelled is not None and is_cancelled()
            with self._lock:
                superseded = _job_superseded_locked()
                if not waiter_cancelled and eff_forbid_seq > 0:
                    waiter_cancelled = eff_forbid_seq in self._cancelled_seqs
                if superseded:
                    return None
                if waiter_cancelled:
                    job.abort_evt.set()
                    return None
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                # Budget expired: return None immediately for smooth 400ms fallback while
                # allowing the background job to warm the ETag cache for the next turn!
                return None
            job.done_evt.wait(timeout=min(0.02, rem))

        with self._lock:
            if (
                job.abort_evt.is_set()
                or self._closed
                or job.cache_key != cache_key
                or job.response is None
                or (is_cancelled is not None and is_cancelled())
                or (eff_forbid_seq > 0 and eff_forbid_seq in self._cancelled_seqs)
                or _job_superseded_locked()
            ):
                return None
            if self._completed.get(host_cfg.name) is job:
                self._completed.pop(host_cfg.name, None)
            out_resp = dict(job.response)
            out_resp["_already_applied"] = job.applied
            out_resp.setdefault("_probe_gen", job.gen)
            return out_resp

    def cancel_prefetch(self, *, seq_id: int | None = None) -> None:
        to_abort: list[_PrefetchJob] = []
        with self._lock:
            if seq_id is not None and seq_id > 0:
                self._cancelled_seqs.add(seq_id)
                if len(self._cancelled_seqs) > 256:
                    for old_s in sorted(self._cancelled_seqs)[:-128]:
                        self._cancelled_seqs.discard(old_s)
            for job in list(self._inflight.values()):
                if seq_id is None or job.seq_id == seq_id:
                    job.abort_evt.set()
                    to_abort.append(job)
            if seq_id is None:
                self._completed.clear()
            else:
                for host_name, comp in list(self._completed.items()):
                    if comp.seq_id == seq_id:
                        self._completed.pop(host_name, None)
        if seq_id is None:
            with self._lock:
                procs = list(self._active_procs)
            for p in procs:
                _terminate_and_reap_proc(p, terminate_residual=False, close_tree=False)
        else:
            for job in to_abort:
                if job.thread is not None and job.thread.is_alive():
                    job.done_evt.wait(timeout=0.15)

    def probe_host_ping(
        self, host_cfg: RemoteHostConfig, *, timeout_sec: float = SSH_DOCTOR_PING_TIMEOUT_SEC
    ) -> tuple[str, int, str]:
        """Synchronous ``doctor --ping`` health check for a configured remote host."""
        t0 = time.monotonic()
        resp, err, is_auth, _ = self._run_ssh_probe_once(
            host_cfg, {"v": 1, "ping_only": True}, timeout_sec=timeout_sec
        )
        ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        if resp is not None and resp.get("ok"):
            py_ver = resp.get("python") or "3.x"
            return "OK", ms, f"OK ({ms}ms, target={host_cfg.ssh_target}, python={py_ver})"
        clean_err = redact_secrets(err or "unreachable", self.env)[:160]
        hint = ""
        if is_auth:
            hint = f"; Fix: verify 'ssh {host_cfg.ssh_target}' succeeds without password prompt"
        else:
            raw_sbin = (host_cfg.ssh_bin or self.remote_cfg.ssh_bin or "ssh").strip().lower()
            if (
                _os_compat.is_wsl_or_posix_host()
                and raw_sbin != "ssh.exe"
                and any(os.path.isfile(c) for c in WSL_SYSTEM32_OPENSSH_Candidates)
            ):
                hint = (
                    f"; WSL2 hint: if VPN/keys live on Windows, set ssh_bin = \"ssh.exe\" "
                    f"or enable networkingMode=mirrored in .wslconfig"
                )
        return "FAIL", ms, f"FAIL ({ms}ms, target={host_cfg.ssh_target}: {clean_err}{hint})"

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for job in self._inflight.values():
                job.abort_evt.set()
            procs = list(self._active_procs)
            threads = [t for t in self._bg_threads if t.is_alive()]
            self._completed.clear()
        for p in procs:
            _terminate_and_reap_proc(p, terminate_residual=False, close_tree=False)
        cur = threading.current_thread()
        deadline = time.monotonic() + 1.5
        for th in threads:
            if th is cur:
                continue
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            th.join(timeout=rem)
        with self._lock:
            self._inflight.clear()
            self._bg_threads = {t for t in self._bg_threads if t.is_alive()}
            self._active_procs = {t for t in self._active_procs if t.is_alive()}
