"""Offline unit & mocked-Windows runtime tests for M1-B1 (native Windows core runtime & ``platform_windows``)."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
from datetime import timezone, timedelta
import errno
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
from typing import Iterator
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _entry  # noqa: E402
from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input import _tmux  # noqa: E402
from agent_voice_input import asr_providers  # noqa: E402
from agent_voice_input import audio_proc  # noqa: E402
from agent_voice_input import cli  # noqa: E402
from agent_voice_input import cli_doctor  # noqa: E402
from agent_voice_input import cli_run  # noqa: E402
from agent_voice_input import config as config_mod  # noqa: E402
from agent_voice_input import control_ipc  # noqa: E402
from agent_voice_input import daemon  # noqa: E402
from agent_voice_input import daemon_pipeline  # noqa: E402
from agent_voice_input import platform_common  # noqa: E402
from agent_voice_input import platform_windows  # noqa: E402
from agent_voice_input import platform_wsl  # noqa: E402
from agent_voice_input import session_ctx  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    Config,
    GeneralHistoryConfig,
    expand_user_path,
    get_cache_dir,
    get_runtime_dir,
    resolve_app_home_dir,
)
from agent_voice_input.general_history import GeneralHistoryStore  # noqa: E402
from agent_voice_input.general_history_store import (  # noqa: E402
    HISTORY_FILENAME,
    GeneralHistoryPersistence,
    compute_receiver_fingerprint,
)
from agent_voice_input.platform_common import ForegroundWindow  # noqa: E402
from agent_voice_input.platform_win_shim import WinShimPlatformBase  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402

_UTC8 = timezone(timedelta(hours=8))
_WIN_SUBPROC_ENV_KEEP = frozenset(
    {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP"}
)


@contextmanager
def _without_os_getuid() -> Iterator[None]:
    """Temporarily remove ``os.getuid`` on POSIX hosts to faithfully simulate Windows."""
    has_orig = hasattr(os, "getuid")
    orig = getattr(os, "getuid", None)
    if has_orig:
        delattr(os, "getuid")
    try:
        yield
    finally:
        if has_orig:
            setattr(os, "getuid", orig)


@contextmanager
def _without_proc_dir() -> Iterator[None]:
    """Make ``/proc`` appear absent on Linux hosts to faithfully simulate Windows."""
    real_isdir = os.path.isdir
    real_path_is_dir = Path.is_dir
    with (
        mock.patch.object(
            os.path,
            "isdir",
            side_effect=lambda p: False if os.fsdecode(os.fspath(p)) == "/proc" else real_isdir(p),
        ),
        mock.patch.object(
            Path,
            "is_dir",
            lambda self: False if os.fsdecode(os.fspath(self)) == "/proc" else real_path_is_dir(self),
        ),
    ):
        yield


def _win_child_env(td: str, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _WIN_SUBPROC_ENV_KEEP}
    env["LOCALAPPDATA"] = td
    env.update(extra)
    return env


def _make_16k_wav(duration_sec: float = 0.2, amplitude: int = 3000) -> bytes:
    n = int(16000 * duration_sec)
    pcm = struct.pack(f"<{n}h", *[amplitude if (i % 20) < 10 else -amplitude for i in range(n)])
    return audio_proc.pack_pcm16_mono_wav(pcm, sample_rate=16000)


class TestWindowsPowerShellAndPaths(unittest.TestCase):
    """PowerShell 5.1 hard-pinning and Windows ``%LOCALAPPDATA%`` default paths."""

    def test_resolve_windows_powershell_hard_pins_ps51_never_pwsh(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winps-") as td:
            root = Path(td)
            ps51 = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            ps51.parent.mkdir(parents=True)
            ps51.write_text("ps51", encoding="utf-8")

            pwsh_dir = root / "pwsh_bin"
            pwsh_dir.mkdir()
            (pwsh_dir / "pwsh.exe").write_text("pwsh7", encoding="utf-8")
            (pwsh_dir / "powershell.exe").write_text("fake-path-ps", encoding="utf-8")

            env = {"SystemRoot": str(root), "PATH": str(pwsh_dir)}
            self.assertEqual(platform_windows.resolve_windows_powershell_exe(env), str(ps51))

            # Case-insensitive env lookup (SYSTEMROOT / windir)
            self.assertEqual(
                platform_windows.resolve_windows_powershell_exe({"windir": str(root)}),
                str(ps51),
            )

            # Missing PS 5.1 NEVER falls back to pwsh or PATH powershell.exe
            empty_root = root / "missing_sysroot"
            with mock.patch.object(platform_windows.os.path, "isfile", return_value=False):
                self.assertIsNone(
                    platform_windows.resolve_windows_powershell_exe(
                        {"SystemRoot": str(empty_root), "PATH": str(pwsh_dir)}
                    )
                )

            # Fallback to DEFAULT_WINDOWS_POWERSHELL_EXE if SystemRoot misses but default exists
            def _only_default(p: str) -> bool:
                return p == platform_windows.DEFAULT_WINDOWS_POWERSHELL_EXE

            with mock.patch.object(platform_windows.os.path, "isfile", side_effect=_only_default):
                self.assertEqual(
                    platform_windows.resolve_windows_powershell_exe({"SystemRoot": str(empty_root)}),
                    platform_windows.DEFAULT_WINDOWS_POWERSHELL_EXE,
                )

    def test_resolve_win_shim_cache_dir_override_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-wincache-") as td:
            ov = Path(td) / "custom-cache"
            self.assertEqual(
                platform_windows.resolve_win_shim_cache_dir({"AGENT_VOICE_INPUT_WIN_CACHE_DIR": str(ov)}),
                ov,
            )
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                got = platform_windows.resolve_win_shim_cache_dir({"LOCALAPPDATA": td})
                self.assertEqual(got, Path(td) / "agent-voice-input" / "cache")
            with mock.patch.object(platform_windows, "get_cache_dir", side_effect=RuntimeError("boom")):
                self.assertIsNone(platform_windows.resolve_win_shim_cache_dir({}))

    def test_windows_default_paths_localappdata_userprofile_overrides_and_entry_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winpaths-") as td:
            local_app = str(Path(td) / "LocalAppData")
            user_prof = str(Path(td) / "UserProfile")
            custom_home = str(Path(td) / "CustomHome")
            custom_rt = str(Path(td) / "CustomRuntime")

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
            ):
                env_local = {"LOCALAPPDATA": local_app, "USERPROFILE": user_prof}
                self.assertEqual(resolve_app_home_dir(env_local), Path(local_app) / "agent-voice-input")
                self.assertEqual(
                    get_runtime_dir(env_local, create=False),
                    Path(local_app) / "agent-voice-input" / "runtime",
                )
                cache_p = get_cache_dir(env_local, create=True)
                self.assertEqual(cache_p, Path(local_app) / "agent-voice-input" / "cache")
                self.assertTrue(cache_p.is_dir())

                # Fallback to %USERPROFILE%\.agent-voice-input when LOCALAPPDATA is unset
                env_prof = {"USERPROFILE": user_prof}
                self.assertEqual(resolve_app_home_dir(env_prof), Path(user_prof) / ".agent-voice-input")
                self.assertEqual(
                    get_runtime_dir(env_prof, create=False),
                    Path(user_prof) / ".agent-voice-input" / "runtime",
                )
                self.assertEqual(
                    get_cache_dir(env_prof, create=False),
                    Path(user_prof) / ".agent-voice-input" / "cache",
                )
                self.assertEqual(expand_user_path("~/sub", env=env_prof), Path(user_prof) / "sub")
                self.assertEqual(expand_user_path("~", env=env_prof), Path(user_prof))

                # Explicit overrides take 100% precedence
                env_explicit = {
                    "LOCALAPPDATA": local_app,
                    "AGENT_VOICE_INPUT_HOME": custom_home,
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": custom_rt,
                }
                self.assertEqual(resolve_app_home_dir(env_explicit), Path(custom_home))
                self.assertEqual(get_runtime_dir(env_explicit, create=False), Path(custom_rt))
                self.assertEqual(get_cache_dir(env_explicit, create=False), Path(custom_home) / "cache")

                # Hermetic empty env -> None for resolve_app_home_dir
                self.assertIsNone(resolve_app_home_dir({}))

            # _entry fast-path runtime dir mirrors Windows defaults identically
            with mock.patch.object(os, "name", "nt"):
                self.assertEqual(
                    _entry._resolve_fast_runtime_dir({"LOCALAPPDATA": local_app}),
                    os.path.join(local_app, "agent-voice-input", "runtime"),
                )
                self.assertEqual(
                    _entry._resolve_fast_runtime_dir({"USERPROFILE": user_prof}),
                    os.path.join(user_prof, ".agent-voice-input", "runtime"),
                )
                self.assertEqual(
                    _entry._resolve_fast_runtime_dir(
                        {"LOCALAPPDATA": local_app, "AGENT_VOICE_INPUT_RUNTIME_DIR": custom_rt}
                    ),
                    custom_rt,
                )

        # POSIX defaults remain 100% unchanged
        with tempfile.TemporaryDirectory(prefix="avi-posixpaths-") as td:
            env_posix = {"HOME": td, "XDG_RUNTIME_DIR": str(Path(td) / "xdg")}
            with mock.patch.object(_os_compat, "is_windows", return_value=False):
                self.assertEqual(resolve_app_home_dir(env_posix), Path(td) / ".agent-voice-input")
                self.assertEqual(
                    get_runtime_dir(env_posix, create=False),
                    Path(td) / "xdg" / "agent-voice-input",
                )
                self.assertEqual(
                    get_cache_dir(env_posix, create=False),
                    Path(td) / ".cache" / "agent-voice-input",
                )


class TestWin32JobObjectAndWindowsPlatform(unittest.TestCase):
    """Win32 Job Object lifecycle, reverse TCP transport, and ``WindowsPlatform`` integration."""

    def test_win32_job_object_lifecycle_and_failure_cleanup(self) -> None:
        # Non-Windows returns None cleanly
        with mock.patch.object(_os_compat, "is_windows", return_value=False):
            self.assertIsNone(_os_compat.Win32JobObject.create_kill_on_close())

        closed_handles: list[int] = []
        fake_api = _os_compat._Win32JobApi(
            create_job_object=mock.Mock(return_value=101),
            set_information_job_object=mock.Mock(return_value=1),
            assign_process_to_job_object=mock.Mock(return_value=1),
            open_process=mock.Mock(return_value=202),
            close_handle=mock.Mock(side_effect=lambda h: closed_handles.append(h) or 1),
            get_last_error=mock.Mock(return_value=5),
            set_last_error=mock.Mock(),
            make_kill_on_close_info=mock.Mock(return_value=(object(), 144)),
        )
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat, "_load_win32_job_api", return_value=fake_api),
        ):
            job = _os_compat.Win32JobObject.create_kill_on_close()
            self.assertIsNotNone(job)
            assert job is not None
            self.assertFalse(job.closed)

            # assign_process via _handle directly
            ok, err = job.assign_process(types.SimpleNamespace(_handle=303, pid=1234))
            self.assertEqual((ok, err), (True, ""))
            fake_api.assign_process_to_job_object.assert_called_with(101, 303)

            # assign_process via pid fallback (OpenProcess -> AssignProcessToJobObject -> CloseHandle)
            ok2, err2 = job.assign_process(types.SimpleNamespace(pid=5678))
            self.assertEqual((ok2, err2), (True, ""))
            fake_api.open_process.assert_called_once()
            self.assertIn(202, closed_handles)

            # assign_process failure returns (False, reason) cleanly
            fake_api.assign_process_to_job_object.return_value = 0
            ok3, err3 = job.assign_process(types.SimpleNamespace(_handle=303, pid=1234))
            self.assertFalse(ok3)
            self.assertIn("winerror=5", err3)

            # Idempotent close releases job handle once
            job.close()
            job.close()
            self.assertTrue(job.closed)
            self.assertEqual(closed_handles.count(101), 1)
            self.assertEqual(job.assign_process(types.SimpleNamespace(pid=1))[0], False)

            # SetInformationJobObject failure closes job handle and raises OSError
            fake_api.set_information_job_object.return_value = 0
            with self.assertRaises(OSError):
                _os_compat.Win32JobObject.create_kill_on_close()
            self.assertEqual(closed_handles.count(101), 2)

            # CreateJobObjectW returning 0 raises OSError
            fake_api.create_job_object.return_value = 0
            with self.assertRaises(OSError):
                _os_compat.Win32JobObject.create_kill_on_close()

    def test_win32_job_object_abi_32bit_and_64bit_offsets(self) -> None:
        # 32-bit Windows ABI (sizeof(size_t) == 4)
        basic32, _, ext32 = _os_compat._build_job_limit_structs(ctypes.c_uint32)
        self.assertEqual(ctypes.sizeof(basic32), 48)
        self.assertEqual(basic32.LimitFlags.offset, 16)
        self.assertEqual(basic32.MinimumWorkingSetSize.offset, 20)
        self.assertEqual(basic32.Affinity.offset, 32)
        self.assertEqual(ext32.IoInfo.offset, 48)
        self.assertEqual(ext32.ProcessMemoryLimit.offset, 96)
        self.assertEqual(ext32.PeakJobMemoryUsed.offset, 108)
        self.assertEqual(ctypes.sizeof(ext32), 112)

        # 64-bit Windows ABI (sizeof(size_t) == 8)
        basic64, _, ext64 = _os_compat._build_job_limit_structs(ctypes.c_uint64)
        self.assertEqual(ctypes.sizeof(basic64), 64)
        self.assertEqual(basic64.LimitFlags.offset, 16)
        self.assertEqual(basic64.MinimumWorkingSetSize.offset, 24)
        self.assertEqual(basic64.Affinity.offset, 48)
        self.assertEqual(ext64.IoInfo.offset, 64)
        self.assertEqual(ext64.ProcessMemoryLimit.offset, 112)
        self.assertEqual(ext64.PeakJobMemoryUsed.offset, 136)
        self.assertEqual(ctypes.sizeof(ext64), 144)

    def test_windows_platform_reverse_tcp_job_object_and_cache_dir(self) -> None:
        fake_shim_script = (
            "import json, socket, sys\n"
            "args = sys.argv[1:]\n"
            "port = int(args[args.index('-Port') + 1])\n"
            "tok = sys.stdin.readline().strip()\n"
            "s = socket.create_connection(('127.0.0.1', port), timeout=5.0)\n"
            "f_r = s.makefile('r', encoding='utf-8', newline='\\n')\n"
            "f_w = s.makefile('w', encoding='utf-8', newline='\\n')\n"
            "f_w.write(json.dumps({'auth': tok}) + '\\n'); f_w.flush()\n"
            "f_w.write(json.dumps({'event': 'ready', 'hotkey': 'RControl', 'trigger_mode': 'hold'}) + '\\n'); f_w.flush()\n"
            "for line in f_r:\n"
            "    msg = json.loads(line)\n"
            "    if msg.get('cmd') == 'ping':\n"
            "        f_w.write(json.dumps({'type': 'pong', 'id': msg.get('id')}) + '\\n'); f_w.flush()\n"
            "    elif msg.get('cmd') == 'quit':\n"
            "        break\n"
            "f_w.close(); f_r.close(); s.close()\n"
        )
        with tempfile.TemporaryDirectory(prefix="avi-winplat-") as td:
            script_path = Path(td) / "fake_tcp_shim.py"
            script_path.write_text(fake_shim_script, encoding="utf-8")
            fake_job = mock.MagicMock(spec=_os_compat.Win32JobObject)
            fake_job.assign_process.return_value = (True, "")

            captured_kwargs: dict[str, object] = {}
            real_popen = subprocess.Popen

            def _recording_popen(*args: object, **kwargs: object) -> subprocess.Popen[str]:
                captured_kwargs.update(kwargs)
                # Strip synthetic creationflags on non-Windows hosts before spawning real python
                kwargs.pop("creationflags", None)
                return real_popen(*args, **kwargs)

            plat = platform_windows.WindowsPlatform(
                Config(),
                env=_win_child_env(td),
                shim_cmd_factory=lambda: [sys.executable, str(script_path)],
            )
            self.assertIsInstance(plat, WinShimPlatformBase)
            self.assertEqual(plat._hotkey_platform_name(), "windows")
            try:
                with (
                    mock.patch.object(_os_compat.Win32JobObject, "create_kill_on_close", return_value=fake_job),
                    mock.patch.object(
                        platform_windows._os_compat,
                        "hidden_subprocess_kwargs",
                        return_value={"creationflags": 0x08000000},
                    ),
                    mock.patch.object(platform_windows.subprocess, "Popen", side_effect=_recording_popen),
                ):
                    plat._ensure_shim(ignore_cooldown=True)
                    self.assertEqual(captured_kwargs.get("creationflags"), 0x08000000)
                    fake_job.assign_process.assert_called_once()
                    self.assertTrue(plat.is_shim_ok())
            finally:
                plat.close()
            fake_job.close.assert_called_once()

            # Verify default _build_shim_cmd appends -CacheDir and uses pinned PS 5.1
            ps51 = Path(td) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            ps51.parent.mkdir(parents=True)
            ps51.write_text("ps51", encoding="utf-8")
            plat_default = platform_windows.WindowsPlatform(
                Config(),
                env={"SystemRoot": td, "LOCALAPPDATA": td},
            )
            try:
                with mock.patch.object(_os_compat, "is_windows", return_value=True):
                    cmd = plat_default._build_shim_cmd()
                self.assertEqual(cmd[0], str(ps51))
                self.assertIn("-CacheDir", cmd)
                idx = cmd.index("-CacheDir")
                self.assertEqual(cmd[idx + 1], str(Path(td) / "agent-voice-input" / "cache"))
            finally:
                plat_default.close()

    def test_windows_platform_job_object_fallback_paths(self) -> None:
        plat = platform_windows.WindowsPlatform(Config(), env={}, shim_cmd_factory=lambda: ["dummy"])
        try:
            fake_proc = mock.MagicMock()
            fake_transport = mock.MagicMock()

            # 1) create_kill_on_close raises OSError -> logs WARN, still spawns transport
            err_buf = io.StringIO()
            with (
                mock.patch.object(_os_compat.Win32JobObject, "create_kill_on_close", side_effect=OSError("nested job")),
                mock.patch.object(
                    platform_windows,
                    "spawn_reverse_tcp_shim_transport",
                    return_value=(fake_proc, fake_transport),
                ),
                mock.patch.object(sys, "stderr", err_buf),
            ):
                p, t = plat._spawn_shim_transport(["dummy"])
            self.assertIs(p, fake_proc)
            self.assertIs(t, fake_transport)
            self.assertIn("Win32 Job Object unavailable", err_buf.getvalue())

            # 2) assign_process returns (False, reason) -> closes job, logs WARN, continues
            bad_job = mock.MagicMock(spec=_os_compat.Win32JobObject)
            bad_job.assign_process.return_value = (False, "access denied")

            def _fake_spawn(cmd_fn, *, popen_fn, **kw):  # type: ignore[no-untyped-def]
                cmd = cmd_fn(43210)
                self.assertIn("-Transport", cmd)
                self.assertIn("43210", cmd)
                with mock.patch.object(platform_windows.subprocess, "Popen", return_value=fake_proc):
                    proc = popen_fn(cmd)
                return proc, fake_transport

            err_buf2 = io.StringIO()
            with (
                mock.patch.object(_os_compat.Win32JobObject, "create_kill_on_close", return_value=bad_job),
                mock.patch.object(platform_windows, "spawn_reverse_tcp_shim_transport", side_effect=_fake_spawn),
                mock.patch.object(sys, "stderr", err_buf2),
            ):
                plat._spawn_shim_transport(["dummy"])
            bad_job.close.assert_called_once()
            self.assertIn("failed to bind win_shim to Job Object", err_buf2.getvalue())

            # 3) spawn failure closes newly created job handle cleanly
            leak_job = mock.MagicMock(spec=_os_compat.Win32JobObject)
            with (
                mock.patch.object(_os_compat.Win32JobObject, "create_kill_on_close", return_value=leak_job),
                mock.patch.object(
                    platform_windows, "spawn_reverse_tcp_shim_transport", side_effect=RuntimeError("handshake timeout")
                ),
            ):
                with self.assertRaises(RuntimeError):
                    plat._spawn_shim_transport(["dummy"])
            leak_job.close.assert_called_once()
        finally:
            plat.close()

    def test_daemon_create_platform_selects_windows_platform(self) -> None:
        with mock.patch.object(daemon.sys, "platform", "win32"):
            plat = daemon.create_platform(Config(), env={})
        try:
            self.assertIsInstance(plat, platform_windows.WindowsPlatform)
        finally:
            plat.close()

    def test_standalone_self_check_probe_and_key_test(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winstd-") as td:
            ps51 = Path(td) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            ps51.parent.mkdir(parents=True)
            ps51.write_text("ps51", encoding="utf-8")
            env = {"SystemRoot": td, "LOCALAPPDATA": td}

            sc_res = subprocess.CompletedProcess(
                ["powershell.exe"], 0, stdout='{"ok": true, "mode": "self-check"}\n', stderr=""
            )
            with mock.patch.object(platform_windows.subprocess, "run", return_value=sc_res):
                ok, payload, err = platform_windows.run_win_shim_self_check(env=env)
            self.assertTrue(ok)
            self.assertTrue(payload.get("ok"))
            self.assertEqual(err, "")

            probe_res = subprocess.CompletedProcess(
                ["powershell.exe"],
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "ps_version": "5.1.22621",
                        "wave_in_devs": 2,
                        "wasapi_ok": True,
                        "wasapi_state": "ok",
                        "hwnd": 7,
                        "process": "WindowsTerminal",
                        "title": "pwsh",
                    }
                ),
                stderr="",
            )
            with (
                mock.patch.object(platform_windows.subprocess, "run", return_value=probe_res),
                mock.patch.object(platform_windows, "detect_windows_bridge_hotkey_conflicts", return_value=[]),
            ):
                info = platform_windows.probe_windows_host(Config(), env=env)
            self.assertTrue(info["powershell_ok"])
            self.assertEqual(info["ps_exe"], str(ps51))
            self.assertTrue(info["wasapi_ok"])
            self.assertEqual(info["bridge_conflicts"], [])

            with mock.patch.object(platform_windows, "stream_key_test_proc", return_value=0) as m_stream:
                rc = platform_windows.run_windows_key_test(Config(), seconds=5, env=env)
            self.assertEqual(rc, 0)
            m_stream.assert_called_once()


class TestWsl2HotkeyConflictDetection(unittest.TestCase):
    """Read-only detection & warning for competing WSL2 / Windows ``win_shim`` bridges."""

    def test_detect_conflicts_handles_wsl2_windows_filters_and_never_kills(self) -> None:
        rows = [
            {
                "ProcessId": 1001,
                "ParentProcessId": 900,
                "CommandLine": (
                    r'"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" '
                    r'-File "\\wsl.localhost\Ubuntu\home\u\win_shim.ps1" -Mode bridge -Hotkey RControl'
                ),
            },
            {
                "ProcessId": 1002,
                "ParentProcessId": 901,
                "CommandLine": (
                    r"powershell.exe -File C:\avi\win_shim.ps1 -Mode bridge -Hotkey F8 -Transport tcp -Port 55555"
                ),
            },
            {
                "ProcessId": 1003,
                "ParentProcessId": 999,
                "CommandLine": (
                    r"powershell.exe -File C:\avi\win_shim.ps1 -Mode bridge -Hotkey RControl -Transport tcp -Port 55556"
                ),
            },
            {
                "ProcessId": 1004,
                "ParentProcessId": 902,
                "CommandLine": r"powershell.exe -File C:\avi\win_shim.ps1 -Mode probe -Hotkey RControl",
            },
        ]
        with (
            mock.patch.object(os, "kill") as m_kill,
            mock.patch.object(cli_run._os_compat, "terminate_process") as m_term,
        ):
            conflicts = platform_windows.detect_windows_bridge_hotkey_conflicts(
                "RControl",
                ignore_ppids=[999],  # filter out our own daemon's bridge
                query_fn=lambda _env: rows,
            )
            m_kill.assert_not_called()
            m_term.assert_not_called()

        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["pid"], 1001)
        self.assertEqual(conflicts[0]["source"], "wsl2")
        self.assertEqual(conflicts[0]["transport"], "stdio")

        warn = platform_windows.format_bridge_conflict_warning("RControl", conflicts)
        self.assertIn("wsl2 pid=1001", warn)
        self.assertIn("agent-voice-input stop", warn)
        self.assertIn("F8", warn)

    def test_query_running_bridges_parses_ps51_single_object_and_array(self) -> None:
        single = subprocess.CompletedProcess(
            ["powershell.exe"],
            0,
            stdout='{"ProcessId": 42, "ParentProcessId": 10, "CommandLine": "win_shim.ps1 -Mode bridge"}\n',
            stderr="",
        )
        with (
            mock.patch.object(platform_windows, "resolve_windows_powershell_exe", return_value="powershell.exe"),
            mock.patch.object(platform_windows.subprocess, "run", return_value=single),
        ):
            res = platform_windows._query_running_win_shim_bridges({})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["ProcessId"], 42)

    def test_detect_conflicts_excludes_self_cim_probe_non_bridge_and_matches_vk_equivalents(self) -> None:
        # 1) Verify CIM query PowerShell command pins UTF-8 output and excludes $PID
        captured_cmd: list[str] = []

        def _capture_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            captured_cmd.extend(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")

        with (
            mock.patch.object(platform_windows, "resolve_windows_powershell_exe", return_value="powershell.exe"),
            mock.patch.object(platform_windows.subprocess, "run", side_effect=_capture_run),
        ):
            self.assertEqual(platform_windows._query_running_win_shim_bridges({}), [])
        self.assertTrue(captured_cmd)
        ps_body = captured_cmd[-1]
        self.assertIn("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)", ps_body)
        self.assertIn("$_.ProcessId -ne $PID", ps_body)

        # Replay the exact CIM probe argv via list2cmdline -> must NEVER self-report as a conflict!
        probe_cmdline = subprocess.list2cmdline(captured_cmd)
        self_probe_rows = [
            {"ProcessId": 2001, "ParentProcessId": 9999, "CommandLine": probe_cmdline},
            {
                "ProcessId": os.getpid(),
                "ParentProcessId": 9999,
                "CommandLine": r"powershell.exe -File C:\avi\win_shim.ps1 -Mode bridge -Hotkey RControl",
            },
            {
                "ProcessId": 2002,
                "ParentProcessId": os.getpid(),
                "CommandLine": r"powershell.exe -File C:\avi\win_shim.ps1 -Mode bridge -Hotkey RControl",
            },
            {
                "ProcessId": 2003,
                "ParentProcessId": 800,
                "CommandLine": (
                    r'powershell.exe -NoProfile -Command "Write-Output \"-File win_shim.ps1 -Mode bridge -Hotkey RControl\""'
                ),
            },
            {
                "ProcessId": 2004,
                "ParentProcessId": 800,
                "CommandLine": r"powershell.exe -File C:\avi\other.ps1 -Mode bridge -Hotkey RControl",
            },
            {
                "ProcessId": 2005,
                "ParentProcessId": 800,
                "CommandLine": r"powershell.exe -File C:\avi\win_shim.ps1 -Hotkey RControl",
            },
            {
                "ProcessId": 2006,
                "ParentProcessId": 800,
                "CommandLine": r"powershell.exe -File C:\avi\win_shim.ps1 -Mode bridge",
            },
            {
                "ProcessId": 2007,
                "ParentProcessId": 800,
                "CommandLine": r"powershell.exe -File C:\avi\win_shim.ps1 -Mode probe -Hotkey RControl",
            },
        ]
        self.assertEqual(
            platform_windows.detect_windows_bridge_hotkey_conflicts(
                "RControl", query_fn=lambda _env: self_probe_rows
            ),
            [],
        )

        # 2) Virtual-key numeric equivalence: RControl <-> 0xA3, F8 <-> 0x77, ROption <-> RAlt <-> 0xA5
        self.assertEqual(platform_windows.resolve_windows_hotkey_vk("RControl"), 0xA3)
        self.assertEqual(platform_windows.resolve_windows_hotkey_vk("0xA3"), 0xA3)
        self.assertEqual(platform_windows.resolve_windows_hotkey_vk("F8"), 0x77)
        self.assertEqual(platform_windows.resolve_windows_hotkey_vk("0x77"), 0x77)
        self.assertEqual(platform_windows.resolve_windows_hotkey_vk("ROption"), 0xA5)
        self.assertEqual(platform_windows.resolve_windows_hotkey_vk("RAlt"), 0xA5)
        self.assertEqual(platform_windows.resolve_windows_hotkey_vk("LWin"), 0x5B)
        self.assertIsNone(platform_windows.resolve_windows_hotkey_vk("Fn"))
        self.assertIsNone(platform_windows.resolve_windows_hotkey_vk("not-a-key"))

        vk_rows = [
            {
                "ProcessId": 3001,
                "ParentProcessId": 810,
                "CommandLine": (
                    r'powershell.exe -File "\\wsl.localhost\Ubuntu\avi\win_shim.ps1" -Mode bridge -Hotkey 0xA3'
                ),
            },
            {
                "ProcessId": 3002,
                "ParentProcessId": 811,
                "CommandLine": (
                    r"powershell.exe -File C:\avi\win_shim.ps1 -Mode bridge -Hotkey 0x77 -Transport tcp -Port 51234"
                ),
            },
        ]
        rc_hits = platform_windows.detect_windows_bridge_hotkey_conflicts("RControl", query_fn=lambda _env: vk_rows)
        self.assertEqual([c["pid"] for c in rc_hits], [3001])
        self.assertEqual(rc_hits[0]["vk"], 0xA3)
        self.assertEqual(rc_hits[0]["source"], "wsl2")

        hex_hits = platform_windows.detect_windows_bridge_hotkey_conflicts("0xA3", query_fn=lambda _env: vk_rows)
        self.assertEqual([c["pid"] for c in hex_hits], [3001])

        f8_hits = platform_windows.detect_windows_bridge_hotkey_conflicts("F8", query_fn=lambda _env: vk_rows)
        self.assertEqual([c["pid"] for c in f8_hits], [3002])
        self.assertEqual(f8_hits[0]["vk"], 0x77)
        self.assertEqual(f8_hits[0]["source"], "windows")


class TestWindowsDaemonLifecycleAndLogRotation(unittest.TestCase):
    """Windows ``start`` (``pythonw``), IPC ``stop``, lock-protected log rotation, and CLI dispatch."""

    def test_resolve_pythonw_and_detached_kwargs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-pyw-") as td:
            py_exe = Path(td) / "python.exe"
            pyw_exe = Path(td) / "pythonw.exe"
            py_exe.write_text("py", encoding="utf-8")
            pyw_exe.write_text("pyw", encoding="utf-8")
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                self.assertEqual(_os_compat.resolve_detached_python_executable(str(py_exe)), str(pyw_exe))
                pyw_exe.unlink()
                self.assertEqual(_os_compat.resolve_detached_python_executable(str(py_exe)), str(py_exe))

                kw = _os_compat.detached_daemon_popen_kwargs()
                expected_flags = (
                    _os_compat._CREATE_NO_WINDOW
                    | _os_compat._DETACHED_PROCESS
                    | _os_compat._CREATE_NEW_PROCESS_GROUP
                )
                self.assertEqual(kw["creationflags"], expected_flags)

    def test_managed_daemon_log_stream_rotates_without_dup2_or_sharing_conflict(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winlog-") as td:
            rt_dir = Path(td)
            log_path = rt_dir / control_ipc.DAEMON_LOG_FILENAME
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(os, "dup2") as m_dup2,
                control_ipc.managed_daemon_log_context(
                    rt_dir, env={"AGENT_VOICE_INPUT_MANAGED_DAEMON_LOG": "1"}
                ) as stream,
            ):
                assert stream is not None
                stream.write("A" * 120 + "\n")
                stream.flush()
                self.assertGreaterEqual(log_path.stat().st_size, 120)
                rotated = control_ipc.rotate_daemon_log_if_needed(log_path, max_bytes=64)
                m_dup2.assert_not_called()
                self.assertTrue(rotated)
                stream.write("fresh-line\n")
                stream.flush()

            bak = rt_dir / "daemon.log.1"
            self.assertTrue(bak.is_file())
            self.assertIn("AAAA", bak.read_text(encoding="utf-8"))
            self.assertEqual(log_path.read_text(encoding="utf-8"), "fresh-line\n")

    def test_managed_daemon_log_rejects_insecure_dir_reparse_owner_and_hardens_existing_acl(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winlogsec-") as td:
            rt_dir = Path(td) / "rt"
            log_path = rt_dir / control_ipc.DAEMON_LOG_FILENAME

            # 1) ensure_secure_dir failure must NOT fall back to plain mkdir or open daemon.log
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(control_ipc, "ensure_secure_dir", side_effect=PermissionError("bad owner")),
            ):
                with self.assertRaises(PermissionError):
                    with control_ipc.managed_daemon_log_context(
                        rt_dir, env={"AGENT_VOICE_INPUT_MANAGED_DAEMON_LOG": "1"}
                    ):
                        pass
            self.assertFalse(rt_dir.exists())
            self.assertFalse(log_path.exists())

            # 2) Existing log file: reparse link & wrong owner rejected before opening
            rt_dir.mkdir(mode=0o700)
            log_path.write_text("existing\n", encoding="utf-8")
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "is_reparse_link",
                    side_effect=lambda st: stat.S_ISREG(st.st_mode),
                ),
            ):
                with self.assertRaises(OSError) as ctx:
                    control_ipc.ManagedDaemonLogStream(log_path)
                self.assertEqual(ctx.exception.errno, errno.ELOOP)

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(control_ipc, "ensure_secure_dir", return_value=rt_dir),
                mock.patch.object(_os_compat, "is_reparse_link", return_value=False),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=False),
            ):
                with self.assertRaises(PermissionError):
                    control_ipc.ManagedDaemonLogStream(log_path)

            # 3) Existing log file owned by current user gets chmod_private(log_path, 0o600) on Windows
            chmod_calls: list[Path] = []
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(control_ipc, "ensure_secure_dir", return_value=rt_dir),
                mock.patch.object(_os_compat, "is_reparse_link", return_value=False),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(
                    _os_compat,
                    "chmod_private",
                    side_effect=lambda p, mode=0o600, **kw: chmod_calls.append(Path(p)),
                ),
            ):
                stream = control_ipc.ManagedDaemonLogStream(log_path)
                try:
                    stream.write("appended\n")
                finally:
                    stream.close()
            self.assertIn(log_path, chmod_calls)
            self.assertIn("appended\n", log_path.read_text(encoding="utf-8"))

    def test_managed_daemon_log_rotation_sharing_conflict_reopen_recovery_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winlogrot-") as td:
            rt_dir = Path(td)
            log_path = rt_dir / control_ipc.DAEMON_LOG_FILENAME
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
            ):
                stream = control_ipc.ManagedDaemonLogStream(log_path)
                try:
                    stream.write("B" * 80 + "\n")

                    # 1) Sharing conflict on os.replace -> returns False, reopens cleanly, writes continue
                    with mock.patch.object(control_ipc.os, "replace", side_effect=PermissionError("locked")):
                        self.assertFalse(stream.rotate_if_needed(max_bytes=32))
                    stream.write("after-conflict\n")
                    self.assertIn("after-conflict\n", log_path.read_text(encoding="utf-8"))

                    # 2) Reopen failure during rotate_if_needed -> leaves _fh=None, next write() recovers
                    real_open_locked = stream._open_locked
                    fail_once = {"flag": True}

                    def _flaky_open() -> None:
                        if fail_once["flag"]:
                            fail_once["flag"] = False
                            raise OSError("transient reopen error")
                        real_open_locked()

                    with mock.patch.object(stream, "_open_locked", side_effect=_flaky_open):
                        self.assertTrue(stream.rotate_if_needed(max_bytes=32))
                    self.assertIsNone(stream._fh)
                    stream.write("recovered-line\n")
                    self.assertEqual(log_path.read_text(encoding="utf-8"), "recovered-line\n")

                    # 2b) ConfigError from ensure_secure_dir during rotate_if_needed reopen -> caught & recovers
                    stream.write("C" * 80 + "\n")
                    real_ensure = control_ipc.ensure_secure_dir
                    cfg_fail_once = {"flag": True}

                    def _flaky_ensure(p: Path) -> Path:
                        if cfg_fail_once["flag"]:
                            cfg_fail_once["flag"] = False
                            raise config_mod.ConfigError("transient dir/ACL verify failure")
                        return real_ensure(p)

                    with mock.patch.object(control_ipc, "ensure_secure_dir", side_effect=_flaky_ensure):
                        self.assertTrue(stream.rotate_if_needed(max_bytes=32))
                    self.assertIsNone(stream._fh)
                    stream.write("recovered-after-config-error\n")
                    self.assertEqual(log_path.read_text(encoding="utf-8"), "recovered-after-config-error\n")

                    # 3) Concurrent writes + rotation under shared lock never raise
                    errs: list[Exception] = []

                    def _writer(tid: int) -> None:
                        try:
                            for i in range(20):
                                stream.write(f"t{tid}-{i}-" + ("z" * 16) + "\n")
                        except Exception as exc:
                            errs.append(exc)

                    def _rotator() -> None:
                        try:
                            for _ in range(8):
                                stream.rotate_if_needed(max_bytes=64)
                        except Exception as exc:
                            errs.append(exc)

                    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(3)]
                    threads.append(threading.Thread(target=_rotator))
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=5.0)
                    self.assertEqual(errs, [])
                finally:
                    stream.close()

    def test_windows_start_and_daemon_propagate_dotenv_runtime_dir_to_managed_log(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-windotenv-") as td:
            home_dir = Path(td) / "home"
            custom_rt = Path(td) / "custom-rt"
            home_dir.mkdir(mode=0o700)
            (home_dir / ".env").write_text(f"AGENT_VOICE_INPUT_RUNTIME_DIR={custom_rt}\n", encoding="utf-8")

            # 1) _cmd_start forwards merged AGENT_VOICE_INPUT_RUNTIME_DIR to Windows child env
            captured_spawn: dict[str, object] = {}

            class _FakeProc:
                pid = 54321

                def poll(self) -> None:
                    return None

            def _fake_spawn(cmd: list[str], *, log_path: Path, env: dict[str, str], popen_fn: object) -> _FakeProc:
                captured_spawn["cmd"] = list(cmd)
                captured_spawn["log_path"] = log_path
                captured_spawn["env"] = dict(env)
                return _FakeProc()

            args = argparse.Namespace(
                config=None,
                asr=None,
                asr_model=None,
                asr_api=None,
                asr_effort=None,
                refiner=None,
                refiner_model=None,
                refiner_api=None,
                effort=None,
            )
            merged_env = {
                "LOCALAPPDATA": td,
                "HOME": str(home_dir),
                "USERPROFILE": str(home_dir),
                "AGENT_VOICE_INPUT_HOME": str(home_dir),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(custom_rt),
            }
            fake_status_ready = {
                "ok": True,
                "pid": 54321,
                "state": "idle",
                "shim_ok": True,
                "pipeline": {"asr": {"ready": True}, "refiner": {"ready": False}},
            }
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "LOCALAPPDATA": td,
                        "HOME": str(home_dir),
                        "USERPROFILE": str(home_dir),
                        "AGENT_VOICE_INPUT_HOME": str(home_dir),
                    },
                    clear=True,
                ),
                mock.patch.object(cli_run.sys, "platform", "win32"),
                mock.patch("shutil.which", return_value=None),
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                mock.patch.object(platform_windows, "detect_windows_bridge_hotkey_conflicts", return_value=[]),
                mock.patch.object(
                    control_ipc,
                    "probe_daemon_status",
                    return_value={"ok": False, "state": "stopped"},
                ),
                mock.patch.object(
                    control_ipc,
                    "send_control_command",
                    return_value=fake_status_ready,
                ) as m_send_cmd,
                mock.patch.object(cli_run._os_compat, "spawn_detached_daemon", side_effect=_fake_spawn),
                mock.patch.object(sys, "stdout", io.StringIO()),
                mock.patch.object(sys, "stderr", io.StringIO()),
            ):
                rc = cli_run._cmd_start(args, merged_env, cfg=Config())
            self.assertEqual(rc, 0)
            m_send_cmd.assert_called_once()
            self.assertEqual(captured_spawn["log_path"], custom_rt / "daemon.log")
            child_env = captured_spawn["env"]
            assert isinstance(child_env, dict)
            self.assertEqual(child_env.get("AGENT_VOICE_INPUT_RUNTIME_DIR"), str(custom_rt))

            # 2) Direct `cli.main(["daemon"])` with runtime dir set ONLY in .env binds & rotates custom_rt/daemon.log
            rotated_in_daemon: list[bool] = []

            class _FakeDaemon:
                def __init__(self, cfg: Config, *, env: dict[str, str], **kw: object) -> None:
                    self.rt = get_runtime_dir(env, create=False)

                def serve_forever(self) -> None:
                    print("D" * 100, flush=True)
                    rotated_in_daemon.append(
                        control_ipc.rotate_daemon_log_if_needed(self.rt / "daemon.log", max_bytes=32)
                    )

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "LOCALAPPDATA": td,
                        "HOME": str(home_dir),
                        "USERPROFILE": str(home_dir),
                        "AGENT_VOICE_INPUT_HOME": str(home_dir),
                        "AGENT_VOICE_INPUT_MANAGED_DAEMON_LOG": "1",
                    },
                    clear=True,
                ),
                mock.patch.object(cli.sys, "platform", "win32"),
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(daemon, "VoiceInputDaemon", _FakeDaemon),
            ):
                rc_d = cli.main(["daemon"])
            self.assertEqual(rc_d, 0)
            self.assertEqual(rotated_in_daemon, [True])
            self.assertTrue((custom_rt / "daemon.log.1").is_file())

    def test_cmd_stop_uses_ipc_first_and_win32_terminate_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winstop-") as td:
            rt = Path(td)
            env = {"AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
            fake_lfd = mock.MagicMock()

            # 1) Graceful IPC shutdown succeeds -> NEVER invokes terminate_process or SIGTERM
            with (
                mock.patch.object(cli_run, "_resolve_daemon_target_pid", return_value=4321),
                mock.patch.object(control_ipc, "send_control_command", return_value={"ok": True, "pid": 4321}),
                mock.patch.object(cli_run, "_try_claim_daemon_lock", return_value=fake_lfd),
                mock.patch.object(cli_run, "_probe_pid_liveness", return_value="gone"),
                mock.patch.object(cli_run._os_compat, "terminate_process") as m_term,
                mock.patch.object(cli_run.os, "kill") as m_kill,
            ):
                rc = cli_run._cmd_stop(env, quiet=True, graceful_timeout_sec=1.0, term_timeout_sec=1.0)
            self.assertEqual(rc, 0)
            m_term.assert_not_called()
            m_kill.assert_not_called()

            # 2) Phase 2 fallback calls _os_compat.terminate_process (not POSIX SIGTERM on Windows)
            terminated = {"done": False}

            def _fake_terminate(pid: int, **kw: object) -> bool:
                terminated["done"] = True
                return True

            with (
                mock.patch.object(cli_run, "_resolve_daemon_target_pid", return_value=4321),
                mock.patch.object(control_ipc, "send_control_command", side_effect=OSError("no ipc")),
                mock.patch.object(cli_run, "_try_claim_daemon_lock", side_effect=[None, fake_lfd]),
                mock.patch.object(control_ipc, "_inspect_daemon_lock_holder", return_value=(True, 4321)),
                mock.patch.object(
                    cli_run,
                    "_probe_pid_liveness",
                    side_effect=lambda _pid: "gone" if terminated["done"] else "alive",
                ),
                mock.patch.object(cli_run, "_is_avi_daemon_pid", return_value=True),
                mock.patch.object(
                    cli_run._os_compat, "terminate_process", side_effect=_fake_terminate
                ) as m_term2,
                mock.patch.object(cli_run._os_compat, "termination_signal_label", return_value="TerminateProcess"),
            ):
                rc2 = cli_run._cmd_stop(env, quiet=True, graceful_timeout_sec=1.0, term_timeout_sec=1.0)
            self.assertEqual(rc2, 0)
            m_term2.assert_called_once()
            self.assertEqual(m_term2.call_args[0][0], 4321)

    def test_windows_stop_ipc_failure_grace_wait_before_terminate_process(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winstopgrace-") as td:
            rt = Path(td)
            env = {"AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
            fake_lfd = mock.MagicMock()

            # 0) Helper contract: Windows preserves full graceful_timeout_sec (not capped at 3.0s); POSIX returns 0.0
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                self.assertEqual(_os_compat.stop_ipc_failed_grace_wait_sec(12.0), 12.0)
                self.assertEqual(_os_compat.stop_ipc_failed_grace_wait_sec(-1.0), 0.0)
            with mock.patch.object(_os_compat, "is_windows", return_value=False):
                self.assertEqual(_os_compat.stop_ipc_failed_grace_wait_sec(12.0), 0.0)

            # 1) Response lost / timeout on Windows: Phase 1 waits full graceful_timeout_sec (e.g. 12s) without TerminateProcess
            seen_budgets: list[float] = []

            def _record_claim_succeeds(_rt: Path, dl: float) -> object:
                seen_budgets.append(dl - time.monotonic())
                return fake_lfd

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(cli_run, "_resolve_daemon_target_pid", return_value=4321),
                mock.patch.object(control_ipc, "send_control_command", side_effect=TimeoutError("reply lost")),
                mock.patch.object(cli_run, "_try_claim_daemon_lock", side_effect=_record_claim_succeeds),
                mock.patch.object(cli_run, "_probe_pid_liveness", return_value="gone"),
                mock.patch.object(cli_run._os_compat, "terminate_process") as m_term,
            ):
                rc = cli_run._cmd_stop(env, quiet=True, graceful_timeout_sec=12.0, term_timeout_sec=1.0)
            self.assertEqual(rc, 0)
            self.assertEqual(len(seen_budgets), 1)
            self.assertGreater(seen_budgets[0], 11.0)
            self.assertLessEqual(seen_budgets[0], 12.1)
            m_term.assert_not_called()

            # 2) Duplicate stop (control.json already removed): bounded grace wait lets daemon finish cleanly
            seen_dup: list[float] = []

            def _record_dup(_rt: Path, dl: float) -> object:
                seen_dup.append(dl - time.monotonic())
                return fake_lfd

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(cli_run, "_resolve_daemon_target_pid", return_value=4321),
                mock.patch.object(control_ipc, "send_control_command", side_effect=FileNotFoundError("control.json gone")),
                mock.patch.object(cli_run, "_try_claim_daemon_lock", side_effect=_record_dup),
                mock.patch.object(cli_run, "_probe_pid_liveness", return_value="gone"),
                mock.patch.object(cli_run._os_compat, "terminate_process") as m_term_dup,
            ):
                rc_dup = cli_run._cmd_stop(env, quiet=True, graceful_timeout_sec=2.0, term_timeout_sec=1.0)
            self.assertEqual(rc_dup, 0)
            self.assertGreater(seen_dup[0], 0.5)
            self.assertLessEqual(seen_dup[0], 2.1)
            m_term_dup.assert_not_called()

            # 3) Concurrent restart during shutdown (with expected_pid): waits cleanly without kill;
            #    and if a new PID takes the lock during wait, refuses to terminate the new daemon.
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(control_ipc, "_inspect_daemon_lock_holder", return_value=(True, 4321)),
                mock.patch.object(control_ipc, "send_control_command", side_effect=ConnectionRefusedError("closing")),
                mock.patch.object(cli_run, "_try_claim_daemon_lock", return_value=fake_lfd),
                mock.patch.object(cli_run, "_probe_pid_liveness", return_value="gone"),
                mock.patch.object(cli_run._os_compat, "terminate_process") as m_term_rst,
            ):
                rc_rst = cli_run._cmd_stop(
                    env, quiet=True, expected_pid=4321, graceful_timeout_sec=4.0, term_timeout_sec=1.0
                )
            self.assertEqual(rc_rst, 0)
            m_term_rst.assert_not_called()

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(
                    control_ipc,
                    "_inspect_daemon_lock_holder",
                    side_effect=[(True, 4321), (True, 9999)],
                ),
                mock.patch.object(control_ipc, "send_control_command", side_effect=ConnectionRefusedError("closing")),
                mock.patch.object(cli_run, "_try_claim_daemon_lock", return_value=None),
                mock.patch.object(cli_run, "_probe_pid_liveness", return_value="alive"),
                mock.patch.object(cli_run._os_compat, "terminate_process") as m_term_chg,
                mock.patch.object(sys, "stderr", io.StringIO()),
            ):
                rc_chg = cli_run._cmd_stop(
                    env, quiet=True, expected_pid=4321, graceful_timeout_sec=0.1, term_timeout_sec=0.1
                )
            self.assertEqual(rc_chg, 1)
            m_term_chg.assert_not_called()

            # 4) Truly hung daemon past bounded grace wait -> re-verifies identity & escalates to TerminateProcess
            hung_term = {"done": False}
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(cli_run, "_resolve_daemon_target_pid", return_value=4321),
                mock.patch.object(control_ipc, "send_control_command", side_effect=TimeoutError("hung")),
                mock.patch.object(cli_run, "_try_claim_daemon_lock", side_effect=[None, fake_lfd]),
                mock.patch.object(control_ipc, "_inspect_daemon_lock_holder", return_value=(True, 4321)),
                mock.patch.object(
                    cli_run,
                    "_probe_pid_liveness",
                    side_effect=lambda _pid: "gone" if hung_term["done"] else "alive",
                ),
                mock.patch.object(cli_run, "_is_avi_daemon_pid", return_value=True),
                mock.patch.object(
                    cli_run._os_compat,
                    "terminate_process",
                    side_effect=lambda pid, **kw: hung_term.__setitem__("done", True) or True,
                ) as m_term_hung,
            ):
                rc_hung = cli_run._cmd_stop(env, quiet=True, graceful_timeout_sec=0.1, term_timeout_sec=0.1)
            self.assertEqual(rc_hung, 0)
            m_term_hung.assert_called_once()
            self.assertEqual(m_term_hung.call_args[0][0], 4321)

    def test_windows_read_process_cmdline_no_ps_fallback_and_utf8_chinese_spaces(self) -> None:
        # 1) On Windows, CIM failure NEVER falls back to POSIX `ps`
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(cli_run._os_compat, "try_read_native_process_cmdline", return_value=(True, None)),
            mock.patch.object(
                cli_run.subprocess, "run", side_effect=AssertionError("POSIX ps must never run on Windows")
            ),
        ):
            self.assertIsNone(cli_run._read_process_cmdline(4321))
            self.assertIsNone(cli_run._is_avi_daemon_pid(4321))

        # Real try_read_native_process_cmdline returns (True, None) on Windows when PS 5.1 is absent
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat.os.path, "isfile", return_value=False),
            mock.patch.object(
                cli_run.subprocess, "run", side_effect=AssertionError("POSIX ps must never run on Windows")
            ),
        ):
            self.assertEqual(_os_compat.try_read_native_process_cmdline(4321), (True, None))
            self.assertIsNone(cli_run._read_process_cmdline(4321))

        # 2) read_windows_process_cmdline pins UTF-8 output and preserves spaces + Chinese paths
        with tempfile.TemporaryDirectory(prefix="avi-wincmd-") as td:
            ps51 = Path(td) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            ps51.parent.mkdir(parents=True)
            ps51.write_text("ps51", encoding="utf-8")
            seen_ps_cmd: list[str] = []

            def _fake_cim_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                seen_ps_cmd.extend(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout='"C:\\Program Files\\语音 输入\\pythonw.exe" -m agent_voice_input.cli daemon\r\n',
                    stderr="",
                )

            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                tokens = _os_compat.read_windows_process_cmdline(
                    4321, env={"SystemRoot": td}, subprocess_run=_fake_cim_run
                )
            self.assertEqual(
                tokens,
                [r"C:\Program Files\语音 输入\pythonw.exe", "-m", "agent_voice_input.cli", "daemon"],
            )
            self.assertIn("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)", seen_ps_cmd[-1])

            # CIM non-zero exit returns None cleanly
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                bad = _os_compat.read_windows_process_cmdline(
                    4321,
                    env={"SystemRoot": td},
                    subprocess_run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="err"),
                )
            self.assertIsNone(bad)

    def test_stream_key_test_proc_cleanup_on_interrupt_and_stubborn_child(self) -> None:
        # 1) Normal exit closes stdout cleanly
        out_buf = io.StringIO()
        with mock.patch.object(sys, "stdout", out_buf):
            rc = platform_common.stream_key_test_proc(
                [sys.executable, "-c", "print('vk=0xA3')"],
            )
        self.assertEqual(rc, 0)
        self.assertIn("vk=0xA3", out_buf.getvalue())

        # 2) KeyboardInterrupt mid-stream terminates, waits, and closes stdout
        fake_stdout = mock.MagicMock()
        fake_stdout.readline.side_effect = KeyboardInterrupt()
        fake_proc = mock.MagicMock()
        fake_proc.stdout = fake_stdout
        fake_proc.poll.return_value = None
        fake_proc.wait.side_effect = [subprocess.TimeoutExpired(["x"], 2), 0]
        with mock.patch.object(platform_common.subprocess, "Popen", return_value=fake_proc):
            with self.assertRaises(KeyboardInterrupt):
                platform_common.stream_key_test_proc(["dummy"])
        fake_proc.terminate.assert_called_once()
        fake_proc.kill.assert_called_once()
        fake_stdout.close.assert_called_once()

    def test_trim_log_file_and_cli_key_test_windows_dispatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-trim-") as td:
            log_path = Path(td) / "daemon.log"
            log_path.write_text("line1\n" + ("x" * 200) + "\nline-last\n", encoding="utf-8")
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                cli_run._trim_log_file_if_needed(log_path, max_bytes=64, keep_bytes=32)
            self.assertIn("line-last", log_path.read_text(encoding="utf-8"))

        with (
            mock.patch.object(cli.sys, "platform", "win32"),
            mock.patch.object(platform_windows, "is_native_windows", return_value=True),
            mock.patch.object(config_mod, "load_config", return_value=(Config(), {})),
            mock.patch.object(platform_windows, "run_windows_key_test", return_value=0) as m_kt,
        ):
            rc = cli.main(["key-test", "--seconds", "3"])
        self.assertEqual(rc, 0)
        m_kt.assert_called_once()


class TestWindowsNoFfmpegFastPathAndDoctor(unittest.TestCase):
    """Graceful no-``ffmpeg`` WAV path and Windows ``doctor`` reporting."""

    def test_audio_and_openrouter_fallback_to_wav_without_ffmpeg(self) -> None:
        wav_bytes = _make_16k_wav(0.2)
        with mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")):
            pcm = audio_proc.decode_to_16k_mono_pcm(wav_bytes, ffmpeg_bin="/nonexistent/ffmpeg")
            self.assertGreater(len(pcm), 0)
            self.assertIsNone(audio_proc.encode_wav_to_mp3_bytes(wav_bytes, ffmpeg_bin="/nonexistent/ffmpeg"))
            out_bytes, fmt = asr_providers._prepare_openrouter_stt_audio(wav_bytes)
            self.assertEqual(fmt, "wav")
            self.assertEqual(out_bytes, wav_bytes)

    def test_append_transcript_record_hardens_existing_and_new_files_on_windows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-wintrans-") as td:
            tdir = Path(td) / "app" / "transcripts"
            tdir.mkdir(parents=True, mode=0o700)
            ts = 1765764000.0
            month_name = time.strftime("%Y-%m", time.localtime(ts))
            month_path = tdir / f"{month_name}.jsonl"
            existing_line = '{"id":"old","raw":"hello"}\n'
            month_path.write_text(existing_line, encoding="utf-8")

            # 1) Existing monthly JSONL gets chmod_private on Windows BEFORE append
            chmod_seen: list[Path] = []
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "chmod_private",
                    side_effect=lambda p, mode=0o600, **kw: chmod_seen.append(Path(p)),
                ),
            ):
                res = audio_proc.append_transcript_record(tdir, {"id": "new1", "raw": "world"}, now_ts=ts)
            self.assertEqual(res, month_path)
            self.assertIn(month_path, chmod_seen)
            lines = month_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)

            # 2) ACL hardening failure on existing file skips archive & preserves original contents untouched
            before_bytes = month_path.read_bytes()
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(_os_compat, "chmod_private", side_effect=PermissionError("acl denied")),
            ):
                res_fail = audio_proc.append_transcript_record(tdir, {"id": "new2", "raw": "skip"}, now_ts=ts)
            self.assertIsNone(res_fail)
            self.assertEqual(month_path.read_bytes(), before_bytes)

            # 3) Reparse link on existing file skips archive & preserves file
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "is_reparse_link",
                    side_effect=lambda st: stat.S_ISREG(st.st_mode),
                ),
            ):
                res_link = audio_proc.append_transcript_record(tdir, {"id": "new3", "raw": "skip"}, now_ts=ts)
            self.assertIsNone(res_link)
            self.assertEqual(month_path.read_bytes(), before_bytes)

            # 4) Newly created monthly JSONL passes path=new_month_path to fchmod_private on Windows
            ts_new = ts + 32 * 86400
            new_month_name = time.strftime("%Y-%m", time.localtime(ts_new))
            new_month_path = tdir / f"{new_month_name}.jsonl"
            fchmod_calls: list[tuple[int, int, Path | None]] = []
            real_fchmod = _os_compat.fchmod_private

            def _spy_fchmod(fd: int, mode: int = 0o600, *, path: Path | str | None = None) -> None:
                fchmod_calls.append((fd, mode, Path(path) if path is not None else None))
                real_fchmod(fd, mode, path=path)

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(_os_compat, "fchmod_private", side_effect=_spy_fchmod),
            ):
                res_new = audio_proc.append_transcript_record(tdir, {"id": "new4", "raw": "fresh"}, now_ts=ts_new)
            self.assertEqual(res_new, new_month_path)
            self.assertTrue(any(mode == 0o600 and p == new_month_path for _, mode, p in fchmod_calls))

    def test_windows_stage1_session_tracker_and_tmux_without_getuid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-winstage1-") as td:
            user_dir = Path(td) / "user"
            rt_dir = Path(td) / "rt"
            user_dir.mkdir(mode=0o700)
            rt_dir.mkdir(mode=0o700)
            env = {
                "HOME": str(user_dir),
                "USERPROFILE": str(user_dir),
                "LOCALAPPDATA": td,
                "AGENT_VOICE_INPUT_HOME": str(Path(td) / "home"),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "PATH": str(Path(td) / "empty-bin"),
            }
            with (
                _without_os_getuid(),
                _without_proc_dir(),
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(session_ctx.sys, "platform", "win32"),
                mock.patch.object(_os_compat, "is_windows", return_value=True),
            ):
                # _tmux helpers degrade cleanly with no os.getuid
                self.assertFalse(_tmux._is_live_owned_socket(Path(td) / "no.sock"))
                self.assertEqual(_tmux._candidate_default_tmux_sockets(env), [])

                tracker = SessionTracker(env=env, home_dir=user_dir, runtime_dir=rt_dir)
                self.assertIsNone(tracker._list_darwin_user_ps_rows())
                self.assertEqual(tracker._probe_tmux(), _tmux.TmuxServerSnapshot())

                for title in ("PowerShell", "", "New Tab", "my-project"):
                    self.assertIsNone(
                        tracker.resolve_session(
                            title,
                            window_process="WindowsTerminal",
                            window_pid=1234,
                        )
                    )

                # Real Stage 1 context resolution through WindowsPlatform + SessionTracker
                plat = platform_windows.WindowsPlatform(Config(), env=env, shim_cmd_factory=lambda: ["dummy"])
                try:
                    st = daemon_pipeline._Stage1State(t_total0=time.monotonic())
                    daemon_pipeline._resolve_stage1_context(
                        st,
                        cfg=Config(),
                        env=env,
                        tracker=tracker,
                        platform=plat,
                        origin_window=ForegroundWindow(
                            process="WindowsTerminal", title="PowerShell", hwnd=77, pid=1234
                        ),
                        window_title_override=None,
                        audio_source="winmm",
                        explicit_mode="",
                        cancel_check=None,
                    )
                    self.assertEqual(st.window_category, "terminal")
                    self.assertTrue(st.should_sync)
                    self.assertIsNone(st.snap)
                finally:
                    plat.close()

    def test_doctor_on_windows_marks_ffmpeg_optional_and_warns_bridge_conflict(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-windoc-") as td:
            user_dir = Path(td) / "user"
            home_dir = Path(td) / "home"
            rt_dir = Path(td) / "rt"
            empty_bin = Path(td) / "empty-bin"
            user_dir.mkdir(mode=0o700)
            home_dir.mkdir(mode=0o700)
            rt_dir.mkdir(mode=0o700)
            empty_bin.mkdir(mode=0o700)
            env = {
                "HOME": str(user_dir),
                "USERPROFILE": str(user_dir),
                "LOCALAPPDATA": td,
                "APPDATA": str(Path(td) / "roaming"),
                "PATH": str(empty_bin),
                "AGENT_VOICE_INPUT_HOME": str(home_dir),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "OPENROUTER_API_KEY": "sk-or-test-key",
            }
            cfg = Config()
            cfg.asr.provider = "openrouter"
            cfg.refiner.enabled = False
            fake_probe = {
                "powershell_ok": True,
                "ps_version": "5.1.22621",
                "ps_exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                "winmm_devs": 1,
                "wasapi_ok": True,
                "wasapi_state": "ok",
                "fg_process": "WindowsTerminal",
                "fg_title": "PowerShell",
                "bridge_conflicts": [
                    {"pid": 8888, "ppid": 7777, "source": "wsl2", "hotkey": "RControl", "transport": "stdio"}
                ],
            }
            out_buf = io.StringIO()
            with (
                _without_os_getuid(),
                _without_proc_dir(),
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(cli_doctor.sys, "platform", "win32"),
                mock.patch.object(session_ctx.sys, "platform", "win32"),
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                mock.patch.object(platform_wsl, "is_wsl", return_value=False),
                mock.patch.object(control_ipc, "_inspect_daemon_lock_holder", return_value=(False, None)),
                mock.patch("shutil.which", return_value=None),
                mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_probe) as m_probe,
                mock.patch.object(sys, "stdout", out_buf),
            ):
                rc = cli_doctor._cmd_doctor(cfg, env, as_json=True)
            self.assertEqual(rc, 0)
            m_probe.assert_called_once()
            report = json.loads(out_buf.getvalue())
            self.assertTrue(report["ok"])
            self.assertFalse(report["ffmpeg_ok"])
            self.assertTrue(any("optional on Windows" in ln for ln in report["lines"]))
            self.assertEqual(len(report["windows"]["bridge_conflicts"]), 1)


class TestGeneralHistoryStoreWindowsPersistence(unittest.TestCase):
    """``general_history_store`` under mocked Windows (``_os_compat`` primitives, no English error matching)."""

    def test_windows_startup_save_reload_and_owner_reparse_rejection(self) -> None:
        fp = compute_receiver_fingerprint(provider="deepseek")
        cfg = GeneralHistoryConfig(enabled=True, scope="global", max_chars=2000, chunk_chars=500)
        with tempfile.TemporaryDirectory(prefix="avi-winhist-") as td:
            app_home = Path(td) / "app"
            env = {"AGENT_VOICE_INPUT_HOME": str(app_home)}

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
            ):
                p1 = GeneralHistoryPersistence(env=env)
                s1 = GeneralHistoryStore(cfg, tz=_UTC8)
                self.assertTrue(
                    p1.startup_after_lock(enabled=True, persist_mode="always", store=s1, receiver_fingerprint=fp)
                )
                s1.append("Windows 原生持久化验证", process="WindowsTerminal", ts=1765764000.0)
                self.assertTrue(p1.save_snapshot(s1, receiver_fingerprint=fp))
                self.assertTrue((app_home / "general" / HISTORY_FILENAME).is_file())
                p1.close_and_release()

                # Reload on second startup
                p2 = GeneralHistoryPersistence(env=env)
                s2 = GeneralHistoryStore(cfg, tz=_UTC8)
                self.assertTrue(
                    p2.startup_after_lock(enabled=True, persist_mode="always", store=s2, receiver_fingerprint=fp)
                )
                self.assertIn("Windows 原生持久化验证", s2.snapshot(process="WindowsTerminal")[0])
                p2.close_and_release()

                # Explicit owner check failure degrades cleanly without matching English error strings
                logs: list[str] = []
                p3 = GeneralHistoryPersistence(env=env, log_fn=logs.append)
                s3 = GeneralHistoryStore(cfg, tz=_UTC8)
                with mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=False):
                    self.assertFalse(
                        p3.startup_after_lock(enabled=True, persist_mode="always", store=s3, receiver_fingerprint=fp)
                    )
                self.assertTrue(any("cannot secure dir" in m for m in logs))
                p3.close_and_release()

                # Reparse link on snapshot file degrades to read-only preserving file
                logs_link: list[str] = []
                p4 = GeneralHistoryPersistence(env=env, log_fn=logs_link.append)
                s4 = GeneralHistoryStore(cfg, tz=_UTC8)

                def _reparse_on_file(st: os.stat_result) -> bool:
                    return stat.S_ISREG(st.st_mode)

                with mock.patch.object(_os_compat, "is_reparse_link", side_effect=_reparse_on_file):
                    ok4 = p4.startup_after_lock(enabled=True, persist_mode="always", store=s4, receiver_fingerprint=fp)
                self.assertTrue(ok4)
                self.assertTrue(p4.read_only_protected)
                self.assertTrue(any("symlink" in m for m in logs_link))
                p4.close_and_release()


@unittest.skipUnless(os.name == "nt", "native Windows host integration checks")
class TestNativeWindowsIntegration(unittest.TestCase):
    """Real Win32 checks executed on native Windows CI / developer machines."""

    def test_real_windows_powershell_job_object_paths_and_log_rotation(self) -> None:
        ps_exe = platform_windows.resolve_windows_powershell_exe()
        self.assertIsNotNone(ps_exe)
        assert ps_exe is not None
        self.assertTrue(ps_exe.lower().endswith("powershell.exe"))

        job = _os_compat.Win32JobObject.create_kill_on_close()
        self.assertIsNotNone(job)
        assert job is not None
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_os_compat.hidden_subprocess_kwargs(),
        )
        try:
            self.assertFalse(job.closed)
            ok, err = job.assign_process(child)
            self.assertTrue(ok, err)
            job.close()
            self.assertTrue(job.closed)
            self.assertIsNotNone(child.wait(timeout=5.0))
        finally:
            job.close()
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5.0)

        with tempfile.TemporaryDirectory(prefix="avi-realwin-") as td:
            log_path = Path(td) / "daemon.log"
            stream = control_ipc.ManagedDaemonLogStream(log_path)
            try:
                stream.write("X" * 100 + "\n")
                stream.flush()
                self.assertTrue(stream.rotate_if_needed(max_bytes=32))
                stream.write("after-rotate\n")
                stream.flush()
            finally:
                stream.close()
            self.assertTrue((Path(td) / "daemon.log.1").is_file())
            self.assertEqual(log_path.read_text(encoding="utf-8"), "after-rotate\n")


if __name__ == "__main__":
    unittest.main()
