"""Minimal shared cross-platform test helpers for native Windows & POSIX parity.

Keeps POSIX assertions 100% intact (``0o600``/``0o700`` modes, ``#!/bin/sh`` scripts)
while giving native Windows tests proper NTFS DACL hardening and executable ``.cmd``
fixtures without duplicating platform conditionals across test modules.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import sysconfig
from typing import Any
import unittest
from unittest import mock

from agent_voice_input import _os_compat


def _resolve_win_powershell() -> str:
    sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(sysroot) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("powershell.exe") or "powershell.exe"


def inspect_windows_ntfs_acl(target: Path) -> dict[str, Any]:
    """Read real Windows NTFS DACL metadata (protected flag, current SID, ACE rules, SDDL)."""
    ps_script = (
        "$acl = Get-Acl -LiteralPath $env:AVI_ACL_PATH; "
        "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value; "
        "$rules = @($acl.Access | ForEach-Object { @{ "
        "sid = $_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value; "
        "rights = $_.FileSystemRights.ToString(); "
        "inherit = $_.InheritanceFlags.ToString(); "
        "type = $_.AccessControlType.ToString(); "
        "inherited = [bool]$_.IsInherited } }); "
        "@{ protected = [bool]$acl.AreAccessRulesProtected; me = $me; sddl = [string]$acl.Sddl; rules = $rules } "
        "| ConvertTo-Json -Depth 4 -Compress"
    )
    env = dict(os.environ)
    env["AVI_ACL_PATH"] = str(target)
    res = subprocess.run(
        [_resolve_win_powershell(), "-NoProfile", "-NonInteractive", "-Command", ps_script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20.0,
        env=env,
        check=True,
    )
    data = json.loads(res.stdout)
    rules = data.get("rules")
    if rules is None:
        data["rules"] = []
    elif isinstance(rules, dict):
        data["rules"] = [rules]
    return data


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
    *,
    allow_inherited_from_private_parent: bool = False,
) -> None:
    """Assert private regular-file permissions on both POSIX and Windows (real NTFS DACL)."""
    if os.name == "nt":
        tc.assertTrue(_os_compat.verify_private_regular_file(path, mode=mode))
        acl = inspect_windows_ntfs_acl(path)
        allowed_sids = {"S-1-5-18", "S-1-5-32-544", acl["me"]}
        rules = acl["rules"]
        tc.assertTrue(rules, f"file DACL has no ACE rules: {path}")
        file_sids = {r["sid"] for r in rules}
        tc.assertIn(acl["me"], file_sids, f"current user missing from file DACL: {path}")
        tc.assertTrue(file_sids <= allowed_sids, f"unexpected file ACE SIDs on {path}: {file_sids}")
        for rule in rules:
            tc.assertEqual(rule["type"], "Allow")
            tc.assertIn("FullControl", rule["rights"])
            tc.assertEqual(rule["inherit"], "None")
        if allow_inherited_from_private_parent:
            if acl["protected"]:
                for rule in rules:
                    tc.assertFalse(rule["inherited"], f"unexpected inherited file ACE on {path}: {rule}")
            else:
                assert_private_dir_mode(tc, path.parent, 0o700)
        else:
            tc.assertTrue(acl["protected"], f"file DACL must be explicitly protected: {path}")
            for rule in rules:
                tc.assertFalse(rule["inherited"], f"unexpected inherited file ACE on {path}: {rule}")
    else:
        tc.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)


def assert_private_dir_mode(
    tc: unittest.TestCase,
    path: Path,
    mode: int = 0o700,
) -> None:
    """Assert private directory permissions on both POSIX and Windows (real NTFS DACL)."""
    if os.name == "nt":
        _os_compat.verify_private_dir(path, mode=mode, tighten=False)
        acl = inspect_windows_ntfs_acl(path)
        tc.assertTrue(acl["protected"], f"directory DACL must be protected: {path}")
        allowed_sids = {"S-1-5-18", "S-1-5-32-544", acl["me"]}
        rules = acl["rules"]
        tc.assertTrue(rules, f"directory DACL has no ACE rules: {path}")
        dir_sids = {r["sid"] for r in rules}
        tc.assertIn(acl["me"], dir_sids, f"current user missing from directory DACL: {path}")
        tc.assertTrue(dir_sids <= allowed_sids, f"unexpected dir ACE SIDs on {path}: {dir_sids}")
        for rule in rules:
            tc.assertFalse(rule["inherited"], f"unexpected inherited dir ACE on {path}: {rule}")
            tc.assertEqual(rule["type"], "Allow")
            tc.assertIn("FullControl", rule["rights"])
            tc.assertIn("ContainerInherit", rule["inherit"])
            tc.assertIn("ObjectInherit", rule["inherit"])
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
                newline="",
            )
            return cmd_path
        cmd_path = directory / f"{stem}.cmd"
        body = "exit /b 0\r\n" if win_cmd_body is None else win_cmd_body
        cmd_path.write_text(f"@echo off\r\n{body}", encoding="utf-8", newline="")
        return cmd_path

    script_path = directory / name
    script_path.write_text(f"#!/bin/sh\n{posix_body}", encoding="utf-8")
    os.chmod(script_path, mode)
    return script_path


def _resolve_windows_venv_launcher(
    *,
    base_prefix: Path | None = None,
    venv_dir: Path | None = None,
    gil_disabled: bool | None = None,
) -> Path:
    """Locate CPython's Windows venv redirector launcher (3.13+ ``venvlauncher.exe`` or 3.10-3.12 ``python.exe``).

    Never falls back to copying ``sys.executable`` directly (which breaks hermetic ``PATH`` DLL
    loading and violates the ``os.getppid() == Popen.pid`` worker PID contract).
    """
    prefix = Path(sys.base_prefix) if base_prefix is None else Path(base_prefix)
    search_dirs: list[Path] = []
    if venv_dir is not None:
        search_dirs.append(Path(venv_dir) / "scripts" / "nt")
    elif base_prefix is None:
        try:
            import venv as _venv_mod

            vfile = getattr(_venv_mod, "__file__", None)
            if vfile:
                search_dirs.append(Path(vfile).resolve().parent / "scripts" / "nt")
        except Exception:
            pass
    base_scripts = prefix / "Lib" / "venv" / "scripts" / "nt"
    if base_scripts not in search_dirs:
        search_dirs.append(base_scripts)

    if gil_disabled is None:
        try:
            gil_disabled = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
        except Exception:
            gil_disabled = False

    names = (
        ("venvlaunchert.exe", "venvlauncher.exe", "python.exe")
        if gil_disabled
        else ("venvlauncher.exe", "python.exe")
    )
    checked: list[str] = []
    for d in search_dirs:
        for nm in names:
            cand = d / nm
            checked.append(str(cand))
            if cand.is_file():
                return cand
    raise RuntimeError(
        "CPython Windows venv launcher not found (expected venvlauncher.exe or python.exe under "
        f"Lib/venv/scripts/nt; checked: {', '.join(checked)})"
    )


def write_fake_python_cli(
    directory: Path,
    name: str,
    script_body: str,
    *,
    mode: int = 0o755,
) -> Path:
    """Create a BatBadBut-compliant fake Python CLI (POSIX shebang; Windows npm ``.cmd`` shim).

    On POSIX, writes ``directory / name`` verbatim (adding ``#!{sys.executable}`` if absent)
    with ``chmod(mode)``. On Windows, emits a standard npm ``.cmd`` shim pointing to
    ``directory / "node_modules" / "_avi_fake_cli" / f"{stem}.js"`` alongside ``pyvenv.cfg``
    and CPython's Windows venv redirector launcher (``venvlauncher.exe`` on 3.13+,
    ``Lib/venv/scripts/nt/python.exe`` on 3.10-3.12) copied as ``node.exe``. This passes
    ``local_cli.resolve_local_cli_command`` end-to-end without mocks, runs cleanly under
    empty/hermetic ``PATH``, preserves ``os.getppid() == Popen.pid``, and forces UTF-8/LF stdio.
    """
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        script_path = directory / name
        body = script_body if script_body.startswith("#!") else f"#!{sys.executable}\n{script_body}"
        script_path.write_text(body, encoding="utf-8")
        os.chmod(script_path, mode)
        return script_path

    stem = (
        name[:-4]
        if name.lower().endswith(".cmd")
        else (name[:-3] if name.endswith(".sh") else name)
    )
    body = script_body
    if body.startswith("#!"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
    win_preamble = (
        "import sys as _avi_sys\n"
        "for _avi_s in (_avi_sys.stdout, _avi_sys.stderr):\n"
        "    if hasattr(_avi_s, 'reconfigure'):\n"
        "        _avi_s.reconfigure(encoding='utf-8', newline='\\n')\n"
        "if hasattr(_avi_sys.stdin, 'reconfigure'):\n"
        "    _avi_sys.stdin.reconfigure(encoding='utf-8')\n"
    )
    nm_dir = directory / "node_modules" / "_avi_fake_cli"
    nm_dir.mkdir(parents=True, exist_ok=True)
    entry_js = nm_dir / f"{stem}.js"
    entry_js.write_text(win_preamble + body, encoding="utf-8")

    node_exe = directory / "node.exe"
    if not node_exe.exists():
        launcher = _resolve_windows_venv_launcher()
        shutil.copy2(launcher, node_exe)
    cfg_file = directory / "pyvenv.cfg"
    if not cfg_file.exists():
        base_exe = Path(getattr(sys, "_base_executable", sys.executable))
        home_dir = base_exe.parent if base_exe.is_file() else Path(sys.base_prefix)
        cfg_file.write_text(f"home = {home_dir}\n", encoding="utf-8")

    cmd_path = directory / f"{stem}.cmd"
    cmd_path.write_text(
        f'@ECHO off\r\n"%~dp0\\node.exe" "%~dp0\\node_modules\\_avi_fake_cli\\{stem}.js" %*\r\n',
        encoding="ascii",
        newline="",
    )
    return cmd_path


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


def win_base_subproc_env() -> dict[str, str]:
    """Minimal OS/UTF-8 env vars required to launch subprocesses cleanly on Windows (POSIX: empty)."""
    if os.name != "nt":
        return {}
    base = {
        k: os.environ[k]
        for k in (
            "SYSTEMROOT",
            "WINDIR",
            "SYSTEMDRIVE",
            "COMSPEC",
            "PATH",
            "PATHEXT",
            "TEMP",
            "TMP",
        )
        if k in os.environ
    }
    base["PYTHONUTF8"] = "1"
    base["PYTHONIOENCODING"] = "utf-8"
    return base


def isolated_git_env(home: Path) -> dict[str, str]:
    """Hermetic Git subprocess env blocking host ``GIT_*`` overrides, global/system gitconfig, and hooks."""
    env = {
        k: v
        for k, v in win_base_subproc_env().items()
        if not k.upper().startswith("GIT_")
    }
    env.update(
        {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
    )
    if os.name == "nt" and "PATHEXT" in os.environ:
        env["PATHEXT"] = os.environ["PATHEXT"]
    return env


@contextlib.contextmanager
def isolated_git_os_environ():
    """Temporarily scrub host ``GIT_*`` overrides from ``os.environ`` for in-process git readers."""
    cleaned = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("GIT_")
    }
    cleaned["GIT_CONFIG_NOSYSTEM"] = "1"
    cleaned["GIT_CONFIG_GLOBAL"] = os.devnull
    cleaned["GIT_ATTR_NOSYSTEM"] = "1"
    with mock.patch.dict(os.environ, cleaned, clear=True):
        yield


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
