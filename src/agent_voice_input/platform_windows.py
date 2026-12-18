"""Native Windows host bridge: thin subclass of ``WinShimPlatformBase`` (Layer 3).

Hard-pins Windows PowerShell 5.1, transports ``win_shim`` JSONL over authenticated
loopback reverse TCP with ``CREATE_NO_WINDOW``, binds ``win_shim`` child processes to
a ``KILL_ON_JOB_CLOSE`` Win32 Job Object (with stdin-EOF fallback), and provides
read-only WSL2/dual-bridge hotkey conflict detection.
"""
from __future__ import annotations

from collections.abc import Collection
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
from typing import Any, Callable, Mapping

from . import _os_compat
from ._shim_transport import ReverseTcpShimTransport, spawn_reverse_tcp_shim_transport
from .config import Config, ConfigError, get_cache_dir, normalize_hotkey_key, redact_secrets
from .platform_common import ForegroundWindow, PasteOutcome, stream_key_test_proc
from .platform_win_shim import (
    SHIM_SCRIPT,
    WIN_COLD_START_PROGRESS_MSG,
    WIN_SHIM_COLD_TIMEOUT_SEC,
    WIN_SLOW_START_NOTICE_SEC,
    WinShimPlatformBase,
    probe_win_shim_host,
    run_win_shim_key_test,
    run_win_shim_self_check_cmd,
)

DEFAULT_WINDOWS_POWERSHELL_EXE = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
WIN_BRIDGE_CONFLICT_PROBE_TIMEOUT_SEC: float = 3.0
_MISSING_PS_ERR = f"Windows PowerShell 5.1 not found at {DEFAULT_WINDOWS_POWERSHELL_EXE}"
_WINDOWS_CANON_VK: dict[str, int] = {
    "RControl": 0xA3,
    "LControl": 0xA2,
    "RAlt": 0xA5,
    "ROption": 0xA5,
    "LAlt": 0xA4,
    "LOption": 0xA4,
    "RShift": 0xA1,
    "LShift": 0xA0,
    "RCommand": 0x5C,
    "LCommand": 0x5B,
    "CapsLock": 0x14,
    "ScrollLock": 0x91,
    "Pause": 0x13,
    "Insert": 0x2D,
    "Space": 0x20,
}
_PS_NON_FILE_CMD_FLAGS = frozenset({"-command", "-c", "-encodedcommand", "-enc", "-ec", "-e"})


def resolve_windows_hotkey_vk(raw: str) -> int | None:
    """Resolve a hotkey name/alias/hex string to its Windows virtual-key code (matches ``NativeBridge.ResolveKeyName``)."""
    try:
        canon = normalize_hotkey_key(raw)
    except ConfigError:
        return None
    if canon in _WINDOWS_CANON_VK:
        return _WINDOWS_CANON_VK[canon]
    if canon.startswith("F") and canon[1:].isdigit():
        fn = int(canon[1:], 10)
        if 1 <= fn <= 24:
            return 0x6F + fn
    if canon.startswith("0x"):
        try:
            vk = int(canon[2:], 16)
            return vk if 0 <= vk <= 0xFF else None
        except ValueError:  # pragma: no cover - guarded by normalize_hotkey_key hex regex
            return None
    return None


def is_native_windows() -> bool:
    """Return True when running on native Windows (``sys.platform == 'win32'``)."""
    return sys.platform == "win32"


def _env_ci(env: Mapping[str, str], name: str) -> str:
    val = env.get(name)
    if val is not None:
        return val.strip()
    low = name.lower()
    for k, v in env.items():
        if k.lower() == low:
            return (v or "").strip()
    return ""


def resolve_windows_powershell_exe(env: Mapping[str, str] | None = None) -> str | None:
    """Locate Windows PowerShell 5.1 at ``%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe``.

    Deliberately NEVER falls back to ``pwsh`` (PowerShell 7+) or arbitrary PATH binaries
    because ``win_shim.ps1`` requires .NET Framework ``CSharpCodeProvider`` in PS 5.1.
    """
    src = os.environ if env is None else env
    sys_root = _env_ci(src, "SystemRoot") or _env_ci(src, "WINDIR") or r"C:\Windows"
    cand = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if os.path.isfile(cand):
        return cand
    if cand.lower() != DEFAULT_WINDOWS_POWERSHELL_EXE.lower() and os.path.isfile(DEFAULT_WINDOWS_POWERSHELL_EXE):
        return DEFAULT_WINDOWS_POWERSHELL_EXE
    return None


def to_native_windows_path(path: str | Path, *, timeout: float = 5.0) -> str:
    """Return a native Windows filesystem path string (no subprocess conversion)."""
    del timeout
    return os.fspath(Path(path))


def resolve_win_shim_cache_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve the native Windows C# shim assembly cache directory."""
    src = os.environ if env is None else env
    raw_override = _env_ci(src, "AGENT_VOICE_INPUT_WIN_CACHE_DIR")
    if raw_override:
        return Path(raw_override)
    try:
        return get_cache_dir(src, create=False)
    except Exception:
        return None


def run_win_shim_self_check(
    mode: str = "self-check",
    *,
    env: Mapping[str, str] | None = None,
    cache_dir: Path | str | None = None,
    timeout: float = 60.0,
) -> tuple[bool, dict[str, Any], str]:
    """Run ``win_shim.ps1 -Mode self-check`` (or ``clip-self-check``) on native Windows."""
    eff_cache = cache_dir if cache_dir is not None else resolve_win_shim_cache_dir(env)
    return run_win_shim_self_check_cmd(
        mode,
        resolve_ps_exe=resolve_windows_powershell_exe,
        to_host_path=to_native_windows_path,
        missing_ps_error=_MISSING_PS_ERR,
        env=env,
        cache_dir=eff_cache,
        timeout=timeout,
        script_path=SHIM_SCRIPT,
        subprocess_run=subprocess.run,
        extra_run_kwargs=_os_compat.hidden_subprocess_kwargs(),
    )


def _tokenize_windows_cmdline(cmdline: str) -> list[str]:
    try:
        tokens = shlex.split(cmdline, posix=False)
    except ValueError:
        tokens = cmdline.split()
    return [t[1:-1] if len(t) >= 2 and t[0] == '"' and t[-1] == '"' else t for t in tokens if t]


def _extract_ps_flag_value(tokens: list[str], flag_name: str, default: str = "") -> str:
    low_flag = flag_name.lower()
    for idx, tok in enumerate(tokens):
        low_tok = tok.lower()
        if low_tok == low_flag and idx + 1 < len(tokens):
            return tokens[idx + 1]
        if low_tok.startswith(f"{low_flag}:"):
            return tok.split(":", 1)[1]
    return default


def _parse_win_shim_file_invocation(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Extract ``(script_path, script_args)`` only for genuine ``powershell ... -File <...win_shim.ps1>`` invocations."""
    if not tokens:
        return None
    for idx in range(1, len(tokens)):
        tok = tokens[idx]
        low_tok = tok.lower()
        flag_head = low_tok.split(":", 1)[0]
        if flag_head in _PS_NON_FILE_CMD_FLAGS:
            return None
        file_arg = ""
        script_args_start = 0
        if low_tok == "-file" and idx + 1 < len(tokens):
            file_arg = tokens[idx + 1].strip()
            script_args_start = idx + 2
        elif low_tok.startswith("-file:"):
            file_arg = tok.split(":", 1)[1].strip()
            script_args_start = idx + 1
        if file_arg:
            basename = file_arg.replace("/", "\\").rsplit("\\", 1)[-1].lower()
            if basename != "win_shim.ps1":
                return None
            return file_arg, tokens[script_args_start:]
    return None


def _query_running_win_shim_bridges(
    env: Mapping[str, str] | None = None,
    *,
    timeout_sec: float = WIN_BRIDGE_CONFLICT_PROBE_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    """Read-only CIM query listing active ``powershell.exe`` processes running ``win_shim.ps1 -Mode bridge``."""
    ps_exe = resolve_windows_powershell_exe(env)
    if not ps_exe:
        return []
    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$p = @(Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" "
        "| Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -like '*win_shim.ps1*' -and $_.CommandLine -like '*-Mode*bridge*' } "
        "| Select-Object ProcessId,ParentProcessId,CommandLine); "
        "if ($p.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject $p -Compress }"
    )
    try:
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=None if env is None else dict(env),
            timeout=max(0.2, float(timeout_sec)), check=False, **_os_compat.hidden_subprocess_kwargs(),
        )
    except Exception:
        return []
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return []
    try:
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    except ValueError:
        return []
    if isinstance(parsed, dict):
        return [parsed]
    return [r for r in parsed if isinstance(r, dict)] if isinstance(parsed, list) else []


def detect_windows_bridge_hotkey_conflicts(
    hotkey: str,
    *,
    env: Mapping[str, str] | None = None,
    ignore_pids: Collection[int] = (),
    ignore_ppids: Collection[int] = (),
    query_fn: Callable[[Mapping[str, str] | None], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Detect other running ``win_shim.ps1 -Mode bridge`` instances using the same hotkey (read-only).

    Never terminates any process; returns structured conflict entries so ``doctor`` and
    ``start`` can warn the user when both WSL2 and native Windows daemons share a hotkey.
    """
    target_vk = resolve_windows_hotkey_vk(hotkey or "RControl")
    if target_vk is None:
        return []
    self_pid = os.getpid()
    ignored_pids = {self_pid} | {int(p) for p in ignore_pids if isinstance(p, int) and p > 0}
    ignored_ppids = {self_pid} | {int(p) for p in ignore_ppids if isinstance(p, int) and p > 0}
    rows = query_fn(env) if query_fn is not None else _query_running_win_shim_bridges(env)
    conflicts: list[dict[str, Any]] = []
    for row in rows:
        try:
            pid = int(row.get("ProcessId") or row.get("pid") or 0)
            ppid = int(row.get("ParentProcessId") or row.get("ppid") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid in ignored_pids or (ppid > 0 and ppid in ignored_ppids):
            continue
        cmdline = str(row.get("CommandLine") or row.get("cmdline") or "").strip()
        if not cmdline:
            continue
        tokens = _tokenize_windows_cmdline(cmdline)
        parsed_file = _parse_win_shim_file_invocation(tokens)
        if parsed_file is None:
            continue
        file_arg, script_tokens = parsed_file
        if _extract_ps_flag_value(script_tokens, "-Mode", "").strip().lower() != "bridge":
            continue
        raw_cand_hk = _extract_ps_flag_value(script_tokens, "-Hotkey", "").strip()
        if not raw_cand_hk:
            continue
        cand_vk = resolve_windows_hotkey_vk(raw_cand_hk)
        if cand_vk is None or cand_vk != target_vk:
            continue
        cand_hk = normalize_hotkey_key(raw_cand_hk)
        raw_transport = _extract_ps_flag_value(script_tokens, "-Transport", "").strip().lower()
        transport = raw_transport or "stdio"
        source = "wsl2" if (transport == "stdio" or "\\\\wsl" in file_arg.lower()) else "windows"
        conflicts.append(
            {
                "pid": pid,
                "ppid": ppid,
                "source": source,
                "hotkey": cand_hk,
                "vk": cand_vk,
                "transport": transport,
            }
        )
    return conflicts


def format_bridge_conflict_warning(hotkey: str, conflicts: Collection[Mapping[str, Any]]) -> str:
    """Format an actionable, non-destructive warning for competing ``win_shim`` bridge instances."""
    items = [c for c in conflicts if isinstance(c, Mapping)]
    if not items:
        return ""
    descs = [f"{c.get('source', 'other')} pid={c.get('pid', '?')} ({c.get('transport', 'stdio')})" for c in items[:3]]
    stop_hint = (
        "stop the WSL2 daemon ('agent-voice-input stop' inside WSL2)"
        if any(str(c.get("source") or "") == "wsl2" for c in items)
        else "stop the other daemon instance"
    )
    return (
        f"competing win_shim bridge detected on hotkey '{hotkey}' ({', '.join(descs)}); "
        f"{stop_hint} or set a different [hotkey].key (e.g. 'F8') in config.toml"
    )


def probe_windows_host(
    cfg: Config,
    env: Mapping[str, str] | None = None,
    *,
    announce_slow: bool = False,
    ignore_pids: Collection[int] = (),
    ignore_ppids: Collection[int] = (),
) -> dict[str, Any]:
    """Probe native Windows PowerShell 5.1, WASAPI microphone state, foreground window, and hotkey conflicts."""
    raw_env = os.environ if env is None else env
    ps_exe = resolve_windows_powershell_exe(raw_env)
    info = probe_win_shim_host(
        cfg,
        resolve_ps_exe=resolve_windows_powershell_exe,
        to_host_path=to_native_windows_path,
        env=raw_env,
        cache_dir=resolve_win_shim_cache_dir(raw_env),
        announce_slow=announce_slow,
        slow_notice_sec=WIN_SLOW_START_NOTICE_SEC,
        slow_notice_msg=WIN_COLD_START_PROGRESS_MSG,
        timeout=WIN_SHIM_COLD_TIMEOUT_SEC,
        script_path=SHIM_SCRIPT,
        subprocess_run=subprocess.run,
        extra_run_kwargs=_os_compat.hidden_subprocess_kwargs(),
    )
    info["ps_exe"] = ps_exe or ""
    if not ps_exe and not info.get("ps_error"):
        info["ps_error"] = _MISSING_PS_ERR
    info["bridge_conflicts"] = detect_windows_bridge_hotkey_conflicts(
        cfg.hotkey.key, env=raw_env, ignore_pids=ignore_pids, ignore_ppids=ignore_ppids
    )
    return info


def run_windows_key_test(
    cfg: Config,
    seconds: int = 10,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    """Run ``win_shim.ps1 -Mode key-test`` using pinned Windows PowerShell 5.1."""
    return run_win_shim_key_test(
        cfg,
        hotkey_platform="windows",
        resolve_ps_exe=resolve_windows_powershell_exe,
        to_host_path=to_native_windows_path,
        missing_ps_error=_MISSING_PS_ERR,
        seconds=seconds,
        env=env,
        cache_dir=resolve_win_shim_cache_dir(env),
        script_path=SHIM_SCRIPT,
        stream_fn=stream_key_test_proc,
        extra_popen_kwargs=_os_compat.hidden_subprocess_kwargs(),
    )


class WindowsPlatform(WinShimPlatformBase):
    """Native Windows host bridge: ``win_shim`` over reverse loopback TCP + Win32 Job Object."""

    def __init__(
        self,
        cfg: Config,
        *,
        env: Mapping[str, str] | None = None,
        shim_cmd_factory: Callable[[], list[str]] | None = None,
    ) -> None:
        self._shim_jobs: dict[int, _os_compat.Win32JobObject] = {}
        self._shim_jobs_lock = threading.Lock()
        super().__init__(cfg, env=env, shim_cmd_factory=shim_cmd_factory, use_wasapi=True)

    def _hotkey_platform_name(self) -> str:
        return "windows"

    def _resolve_powershell_exe(self) -> str | None:
        return resolve_windows_powershell_exe(self.env)

    def _missing_powershell_error(self) -> str:
        return _MISSING_PS_ERR

    def _to_host_path(self, path: str | Path, *, timeout: float = 5.0) -> str:
        return to_native_windows_path(path, timeout=timeout)

    def _standalone_subprocess_kwargs(self) -> dict[str, Any]:
        return _os_compat.hidden_subprocess_kwargs()

    def _standalone_cache_dir(self) -> Path | str | None:
        return resolve_win_shim_cache_dir(self.env)

    def _build_shim_cmd(self, *, stop_evt: threading.Event | None = None) -> list[str]:
        cmd = super()._build_shim_cmd(stop_evt=stop_evt)
        if self._shim_cmd_factory is not None:
            return cmd
        cache_dir = resolve_win_shim_cache_dir(self.env)
        if cache_dir is not None and str(cache_dir).strip():
            cmd.extend(["-CacheDir", to_native_windows_path(cache_dir)])
        return cmd

    def _spawn_shim_transport(
        self,
        cmd: list[str],
        *,
        handshake_timeout_sec: float | None = None,
        stop_evt: threading.Event | None = None,
    ) -> tuple[subprocess.Popen[str], ReverseTcpShimTransport | None]:
        eff_timeout = (
            float(handshake_timeout_sec)
            if handshake_timeout_sec is not None and handshake_timeout_sec > 0.0
            else float(self._shim_ready_timeout)
        )
        job: _os_compat.Win32JobObject | None = None
        try:
            job = _os_compat.Win32JobObject.create_kill_on_close()
        except OSError as exc:
            msg = redact_secrets(str(exc), self.env, cfg=self.cfg)
            print(
                f"[agent-voice-input] WARN: Win32 Job Object unavailable ({msg}); "
                "relying on stdin-EOF fuse for win_shim cleanup.",
                file=sys.stderr, flush=True,
            )

        job_assigned = False

        def _cmd_for_port(port: int) -> list[str]:
            if any(tok.lower() == "-transport" for tok in cmd):
                return [str(port) if tok == "{port}" else tok for tok in cmd]
            return [*cmd, "-Transport", "tcp", "-Port", str(port)]

        def _popen_hidden_in_job(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:
            nonlocal job, job_assigned
            for k, v in _os_compat.hidden_subprocess_kwargs().items():
                kwargs.setdefault(k, v)
            proc = subprocess.Popen(*args, **kwargs)
            if job is not None:
                ok, err = job.assign_process(proc)
                if ok:
                    job_assigned = True
                else:
                    safe_err = redact_secrets(err, self.env, cfg=self.cfg)
                    print(
                        f"[agent-voice-input] WARN: failed to bind win_shim to Job Object ({safe_err}); "
                        "continuing with stdin-EOF cleanup fuse.",
                        file=sys.stderr, flush=True,
                    )
                    job.close()
                    job = None
            return proc

        try:
            proc, transport = spawn_reverse_tcp_shim_transport(
                _cmd_for_port, env=self.env, handshake_timeout_sec=eff_timeout,
                stop_evt=stop_evt, popen_fn=_popen_hidden_in_job,
            )
        except BaseException:
            if job is not None:
                job.close()
            raise

        if job is not None and job_assigned:
            with self._shim_jobs_lock:
                self._shim_jobs[id(proc)] = job
        elif job is not None:
            job.close()
        return proc, transport

    def _reap_owned_shim(self, proc: subprocess.Popen[str] | None) -> None:
        try:
            super()._reap_owned_shim(proc)
        finally:
            if proc is not None:
                with self._shim_jobs_lock:
                    job = self._shim_jobs.pop(id(proc), None)
                if job is not None:
                    job.close()

    def close(self, *, deadline: float | None = None) -> None:
        try:
            super().close(deadline=deadline)
        finally:
            with self._shim_jobs_lock:
                leftover = list(self._shim_jobs.values())
                self._shim_jobs.clear()
            for job in leftover:
                job.close()


__all__ = [
    "DEFAULT_WINDOWS_POWERSHELL_EXE", "ForegroundWindow", "PasteOutcome", "SHIM_SCRIPT",
    "WIN_BRIDGE_CONFLICT_PROBE_TIMEOUT_SEC", "WinShimPlatformBase", "WindowsPlatform",
    "detect_windows_bridge_hotkey_conflicts", "format_bridge_conflict_warning",
    "is_native_windows", "probe_windows_host", "resolve_win_shim_cache_dir",
    "resolve_windows_hotkey_vk", "resolve_windows_powershell_exe", "run_win_shim_self_check",
    "run_windows_key_test", "to_native_windows_path",
]
