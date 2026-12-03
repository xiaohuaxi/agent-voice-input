"""Shared Linux desktop hotkey command/executable helpers and timeout primitives (Tier 3)."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import sys
import time
from typing import Mapping, Sequence

_PASSTHROUGH_ENV_KEYS: tuple[str, ...] = (
    "AGENT_VOICE_INPUT_HOME",
    "AGENT_VOICE_INPUT_CONFIG",
    "AGENT_VOICE_INPUT_RUNTIME_DIR",
)
_UNSET_BINDING = object()


def _step_timeout(
    cap_sec: float,
    deadline: float | None,
    *,
    min_sec: float = 0.05,
) -> float | None:
    if deadline is None:
        return max(min_sec, float(cap_sec))
    rem = deadline - time.monotonic()
    if rem < min_sec:
        return None
    return min(float(cap_sec), rem)


def resolve_cli_executable(
    env: Mapping[str, str] | None = None,
    *,
    cli_path: str | Path | None = None,
) -> str:
    """Resolve an absolute executable path for ``agent-voice-input`` safe for GNOME non-interactive PATH."""
    src_env = os.environ if env is None else env
    if cli_path is not None and str(cli_path).strip():
        return os.path.abspath(os.path.expanduser(str(cli_path).strip()))

    if found := shutil.which("agent-voice-input", path=src_env.get("PATH")):
        return os.path.abspath(found)

    argv0 = (sys.argv[0] if sys.argv else "").strip()
    if argv0 and Path(argv0).name == "agent-voice-input":
        abs_argv0 = os.path.abspath(os.path.expanduser(argv0))
        if os.path.isfile(abs_argv0) and os.access(abs_argv0, os.X_OK):
            return abs_argv0

    home = (src_env.get("HOME") or os.path.expanduser("~") or "").strip()
    if home:
        local_bin = os.path.join(os.path.expanduser(home), ".local", "bin", "agent-voice-input")
        if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
            return os.path.abspath(local_bin)

    py_exe = os.path.abspath(sys.executable or "/usr/bin/python3")
    return py_exe


def build_hotkey_argv(
    subcommand_args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cli_path: str | Path | None = None,
) -> list[str]:
    """Build an absolute argv list for desktop hotkey triggers (preserving custom AVI path env vars)."""
    src_env = os.environ if env is None else env
    exe = resolve_cli_executable(src_env, cli_path=cli_path)
    cmd_parts: list[str] = []

    env_overrides: list[str] = []
    for key in _PASSTHROUGH_ENV_KEYS:
        val = (src_env.get(key) or "").strip()
        if val:
            env_overrides.append(f"{key}={val}")
    if env_overrides:
        env_bin = shutil.which("env", path=src_env.get("PATH")) or "/usr/bin/env"
        cmd_parts.append(env_bin)
        cmd_parts.extend(env_overrides)

    if Path(exe).name.startswith("python"):
        cmd_parts.extend([exe, "-m", "agent_voice_input"])
    else:
        cmd_parts.append(exe)
    cmd_parts.extend(str(a) for a in subcommand_args)
    return cmd_parts


def _is_command_executable_valid(command: str) -> bool:
    cmd = (command or "").strip()
    if not cmd:
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    idx = 0
    if tokens and Path(tokens[0]).name == "env":
        idx = 1
        while idx < len(tokens) and ("=" in tokens[idx] or tokens[idx].startswith("-")):
            idx += 1
    if idx >= len(tokens):
        return False
    exe = tokens[idx]
    return os.path.isabs(exe) and os.path.isfile(exe) and os.access(exe, os.X_OK)


__all__ = [
    "build_hotkey_argv",
    "resolve_cli_executable",
]
