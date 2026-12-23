"""Minimal shared cross-platform test helpers for native Windows & POSIX parity.

Keeps POSIX assertions 100% intact (``0o600``/``0o700`` modes, ``#!/bin/sh`` scripts)
while giving native Windows tests proper NTFS DACL hardening and executable ``.cmd``
fixtures without duplicating platform conditionals across test modules.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import stat
import sys
import unittest
from unittest import mock

from agent_voice_input import _os_compat


def harden_private_path(
    path: Path,
    *,
    mode: int | None = None,
    is_dir: bool | None = None,
) -> None:
    """Apply private permissions (POSIX ``chmod``; Windows protected NTFS DACL)."""
    eff_is_dir = path.is_dir() if is_dir is None else bool(is_dir)
    eff_mode = (0o700 if eff_is_dir else 0o600) if mode is None else mode
    _os_compat.chmod_private(path, eff_mode, is_dir=eff_is_dir)


def assert_private_file_mode(
    tc: unittest.TestCase,
    path: Path,
    mode: int = 0o600,
) -> None:
    """Assert private regular-file permissions on both POSIX and Windows."""
    if os.name == "nt":
        tc.assertTrue(_os_compat.verify_private_regular_file(path, mode=mode))
    else:
        tc.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)


def write_fake_cli_script(
    directory: Path,
    name: str,
    *,
    posix_body: str = "exit 0\n",
    win_cmd_body: str | None = None,
    win_py_body: str | None = None,
    mode: int = 0o755,
) -> Path:
    """Create a cross-platform fake CLI executable (POSIX shell script or Windows ``.cmd``)."""
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        stem = name[:-3] if name.endswith(".sh") else name
        if win_py_body is not None:
            py_path = directory / f"{stem}.py"
            py_path.write_text(win_py_body, encoding="utf-8")
            cmd_path = directory / f"{stem}.cmd"
            cmd_path.write_text(
                f'@"{sys.executable}" "{py_path}" %*\r\n',
                encoding="utf-8",
            )
            return cmd_path
        cmd_path = directory / f"{stem}.cmd"
        body = "exit /b 0\r\n" if win_cmd_body is None else win_cmd_body
        cmd_path.write_text(f"@echo off\r\n{body}", encoding="utf-8")
        return cmd_path

    script_path = directory / name
    script_path.write_text(f"#!/bin/sh\n{posix_body}", encoding="utf-8")
    os.chmod(script_path, mode)
    return script_path


def write_fake_exe_stub(directory: Path, name: str, *, mode: int = 0o755) -> Path:
    """Create a zero-subprocess PATH discovery stub (POSIX ``#!/bin/sh``; Windows ``.exe``)."""
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        exe_path = directory / f"{name}.exe"
        exe_path.write_bytes(b"MZ-stub")
        return exe_path
    script_path = directory / name
    script_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(script_path, mode)
    return script_path


def win_live_registry_pid_context() -> contextlib.AbstractContextManager[object]:
    """Allow test-registered ``agent_pid=os.getpid()`` entries to pass Windows live-PID/lock checks."""
    if os.name != "nt":
        return contextlib.nullcontext()
    my_pid = os.getpid()
    stack = contextlib.ExitStack()

    @contextlib.contextmanager
    def _ctx():
        with stack:
            stack.enter_context(
                mock.patch(
                    "agent_voice_input.session_registry._is_windows_record_pid_live",
                    side_effect=lambda rec, _cli: rec.get("agent_pid") == my_pid,
                )
            )
            stack.enter_context(
                mock.patch(
                    "agent_voice_input._os_compat.verify_windows_agy_presence_lock",
                    side_effect=lambda _lock_file, *, owner_pid=0, owner_created_at=0: (
                        "valid" if owner_pid == my_pid else "lock_released"
                    ),
                )
            )
            yield

    return _ctx()
