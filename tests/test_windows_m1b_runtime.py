"""Offline unit & mocked-Windows runtime tests for M1-B1 (native Windows core runtime & ``platform_windows``)."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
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
from agent_voice_input import cli_common  # noqa: E402
from agent_voice_input import cli_doctor  # noqa: E402
from agent_voice_input import cli_run  # noqa: E402
from agent_voice_input import cli_setup  # noqa: E402
from agent_voice_input import config as config_mod  # noqa: E402
from agent_voice_input import control_ipc  # noqa: E402
from agent_voice_input import daemon  # noqa: E402
from agent_voice_input import daemon_pipeline  # noqa: E402
from agent_voice_input import hotwords  # noqa: E402
from agent_voice_input import hotwords_edit  # noqa: E402
from agent_voice_input import local_cli  # noqa: E402
from agent_voice_input import platform_common  # noqa: E402
from agent_voice_input import platform_win_shim  # noqa: E402
from agent_voice_input import platform_windows  # noqa: E402
from agent_voice_input import platform_wsl  # noqa: E402
from agent_voice_input import refiner  # noqa: E402
from agent_voice_input import refiner_agy  # noqa: E402
from agent_voice_input import refiner_codex_cli  # noqa: E402
from agent_voice_input import refiner_core  # noqa: E402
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

            # _entry fast-path is POSIX-only; on Windows both helpers return None immediately
            with mock.patch.object(os, "name", "nt"):
                self.assertIsNone(_entry._resolve_fast_runtime_dir({"LOCALAPPDATA": local_app}))
                self.assertIsNone(_entry._resolve_fast_runtime_dir({"USERPROFILE": user_prof}))
                self.assertIsNone(
                    _entry._resolve_fast_runtime_dir(
                        {"LOCALAPPDATA": local_app, "AGENT_VOICE_INPUT_RUNTIME_DIR": custom_rt}
                    )
                )
                self.assertIsNone(
                    _entry._try_fast_control_command(["toggle"], env={"LOCALAPPDATA": local_app})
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
            with ExitStack() as stack:
                for cm in (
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
                    mock.patch.object(sys, "stdout", out_buf),
                ):
                    stack.enter_context(cm)
                m_probe = stack.enter_context(
                    mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_probe)
                )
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


@contextmanager
def _without_os_fchmod() -> Iterator[None]:
    """Temporarily remove ``os.fchmod`` on POSIX hosts to faithfully simulate Windows."""
    has_orig = hasattr(os, "fchmod")
    orig = getattr(os, "fchmod", None)
    if has_orig:
        delattr(os, "fchmod")

    def _sim_win_create_exclusive(path: str | os.PathLike[str]) -> int:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        return os.open(os.fspath(path), flags, 0o600)

    try:
        if has_orig:
            with mock.patch.object(
                _os_compat._zerokit_private_fs,
                "create_private_exclusive_fd",
                side_effect=_sim_win_create_exclusive,
            ):
                yield
        else:
            yield
    finally:
        if has_orig:
            setattr(os, "fchmod", orig)


class TestWindowsM1HealthFixes(unittest.TestCase):
    """Regression coverage for M1 health-check fixes (init, O_BINARY, refiner gating, CacheDir, N1/N2)."""

    def test_windows_init_first_repeat_force_and_optional_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-win-init-") as td:
            local_app = Path(td) / "LocalAppData"
            local_app.mkdir()
            env_base = {"LOCALAPPDATA": str(local_app), "PATH": ""}
            private_created: list[Path] = []
            real_create_excl = _os_compat.create_private_exclusive_fd

            def _record_excl(path: os.PathLike[str] | str, mode: int = 0o600) -> int:
                private_created.append(Path(path))
                return real_create_excl(path, mode)

            with (
                _without_os_fchmod(),
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch(
                    "agent_voice_input.cli_setup._os_compat.create_private_exclusive_fd",
                    side_effect=_record_excl,
                ),
                mock.patch.object(cli_setup, "_init_linux_desktop_shortcuts") as mock_linux_sc,
                mock.patch.object(cli_common, "_format_integrate_tip_lines") as mock_integ_tip,
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
            ):
                # 1. First init without keys or ffmpeg
                buf1 = io.StringIO()
                with mock.patch("sys.stdout", buf1):
                    rc1 = cli_setup._cmd_init(env=env_base)
                self.assertEqual(rc1, 0)
                out1 = buf1.getvalue()
                app_home = local_app / "agent-voice-input"
                cfg_file = app_home / "config.toml"
                env_file = app_home / ".env"
                gi_file = app_home / ".gitignore"
                hw_file = app_home / "hotwords" / "personal.txt"
                for p in (cfg_file, env_file, gi_file, hw_file):
                    self.assertTrue(p.is_file(), f"missing {p}")
                self.assertIn(env_file, private_created)
                self.assertIn(cfg_file, private_created)
                self.assertNotIn(gi_file, private_created)
                self.assertNotIn("sudo apt install ffmpeg", out1)
                self.assertIn("optional on Windows", out1)
                self.assertNotIn("&&", out1)
                self.assertNotIn("; agent-voice-input start", out1)
                self.assertIn(
                    "agent-voice-input doctor --ping; if ($LASTEXITCODE -eq 0) { agent-voice-input start }",
                    out1,
                )
                self.assertIn(f'notepad "{env_file}"', out1)
                self.assertNotIn("nano ", out1)
                mock_linux_sc.assert_not_called()
                mock_integ_tip.assert_not_called()

                # 2. Repeat init keeps existing files
                env_file.write_text("OPENROUTER_API_KEY=sk-win-keep-123456\n", encoding="utf-8")
                hw_file.write_text("WinKeepTerm\n", encoding="utf-8")
                buf2 = io.StringIO()
                with mock.patch("sys.stdout", buf2):
                    rc2 = cli_setup._cmd_init(env=env_base)
                self.assertEqual(rc2, 0)
                out2 = buf2.getvalue()
                self.assertIn("kept", out2)
                self.assertIn("ready out of the box", out2)
                self.assertNotIn("host dependency missing", out2)
                self.assertNotIn("&&", out2)
                self.assertNotIn("; agent-voice-input start", out2)
                self.assertIn(
                    "agent-voice-input doctor --ping; if ($LASTEXITCODE -eq 0) { agent-voice-input start }",
                    out2,
                )

                # 3. init --force updates config.toml while preserving .env and personal hotwords
                buf3 = io.StringIO()
                with mock.patch("sys.stdout", buf3):
                    rc3 = cli_setup._cmd_init(force=True, hotkey="F8", env=env_base)
                self.assertEqual(rc3, 0)
                self.assertIn('key = "F8"', cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(
                    env_file.read_text(encoding="utf-8"),
                    "OPENROUTER_API_KEY=sk-win-keep-123456\n",
                )
                self.assertEqual(hw_file.read_text(encoding="utf-8"), "WinKeepTerm\n")

                # 4. Custom --config path with spaces uses PowerShell-safe quoting
                spaced_cfg = Path(td) / "My Configs" / "custom.toml"
                buf4 = io.StringIO()
                with mock.patch("sys.stdout", buf4):
                    rc4 = cli_setup._cmd_init(config_path=spaced_cfg, env=env_base)
                self.assertEqual(rc4, 0)
                self.assertIn(f'--config "{spaced_cfg}"', buf4.getvalue())
                self.assertNotIn("&&", buf4.getvalue())
                self.assertIn("if ($LASTEXITCODE -eq 0)", buf4.getvalue())

        install_ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertIn('-Arguments @("doctor", "--json") -TimeoutSec 200', install_ps1)
        self.assertIn("if ($LASTEXITCODE -eq 0)", install_ps1)
        self.assertNotIn('doctor --ping; " + $runCmd + " start', install_ps1)

    def test_o_binary_preservation_for_failed_audio_diag_and_hotwords(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-obinary-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            # WAV payload containing dense 0x0A (\n), 0x0D 0x0A (\r\n), and 0x1A (Ctrl+Z EOF) bytes
            tricky_pcm = (b"\x0a\x00\x0d\x0a\x1a\x00\x0a\x0a" * 200)
            wav_payload = audio_proc.pack_pcm16_mono_wav(tricky_pcm, sample_rate=16000)

            seen_flags: list[tuple[str, int]] = []
            real_os_open = os.open
            native_has_o_binary = hasattr(os, "O_BINARY")
            fake_o_binary = getattr(os, "O_BINARY", 0x8000)

            def _tracking_open(path: str, flags: int, mode: int = 0o777) -> int:
                seen_flags.append((os.path.basename(path), flags))
                actual_flags = flags if native_has_o_binary else (flags & ~fake_o_binary)
                return real_os_open(path, actual_flags, mode)

            with (
                mock.patch.object(os, "O_BINARY", fake_o_binary, create=True),
                mock.patch.object(os, "open", side_effect=_tracking_open),
            ):
                saved = audio_proc.save_failed_audio(wav_payload, rt, duration_sec=1.0, label="obinary")
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertEqual(saved.read_bytes(), wav_payload)

                for idx in range(12):
                    control_ipc.append_diag_record(
                        rt,
                        {"seq": idx, "note": f"line-{idx}\nsecond", "zh": "语音测试"},
                    )
                hist = control_ipc.read_diag_history(rt, limit=5)
                self.assertEqual([r["seq"] for r in hist], [7, 8, 9, 10, 11])
                self.assertEqual(hist[-1]["note"], "line-11\nsecond")

                # Hotwords read/edit must also open with O_BINARY so CRLF bytes stay exact
                app_home = Path(td) / "app_home"
                hw_dir = app_home / "hotwords"
                hw_dir.mkdir(parents=True)
                hw_path = hw_dir / "personal.txt"
                crlf_bytes = b"AlphaTerm\r\nBetaTerm\r\n"
                hw_path.write_bytes(crlf_bytes)
                tbl = hotwords.load_hotwords_table(env={"AGENT_VOICE_INPUT_HOME": str(app_home)}, use_cache=False)
                self.assertEqual([e.term for e in tbl.entries], ["AlphaTerm", "BetaTerm"])
                changed = hotwords_edit.replace_hotwords_file_if_unchanged(
                    hw_path,
                    crlf_bytes,
                    "AlphaTerm\r\nBetaTerm\r\nGammaTerm\r\n",
                    env={"AGENT_VOICE_INPUT_HOME": str(app_home)},
                )
                self.assertTrue(changed)
                self.assertEqual(hw_path.read_bytes(), b"AlphaTerm\r\nBetaTerm\r\nGammaTerm\r\n")

            wav_opens = [fl for name, fl in seen_flags if name.endswith(".tmp") and "obinary" in name]
            diag_opens = [fl for name, fl in seen_flags if name == control_ipc.DIAG_FILENAME]
            hw_opens = [fl for name, fl in seen_flags if name == "personal.txt"]
            self.assertTrue(wav_opens and all(fl & fake_o_binary for fl in wav_opens))
            self.assertTrue(len(diag_opens) >= 2 and all(fl & fake_o_binary for fl in diag_opens))
            self.assertTrue(len(hw_opens) >= 2 and all(fl & fake_o_binary for fl in hw_opens))

    def test_windows_m3_refiner_routing_codex_cli_agy_and_oauth_preservation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-win-refgate-") as td:
            fake_codex = Path(td) / "codex.exe"
            fake_codex.write_bytes(b"MZ-stub-codex")
            fake_agy = Path(td) / "agy.exe"
            fake_agy.write_bytes(b"MZ-stub-agy")
            bad_bat = Path(td) / "bad.bat"
            bad_bat.write_text("@echo off\r\n", encoding="ascii")
            env_api = {
                "AGENT_VOICE_INPUT_HOME": td,
                "OPENROUTER_API_KEY": "dummy-openrouter",
                "CODEX_BIN": str(fake_codex),
                "AGY_BIN": str(fake_agy),
            }
            cfg_auto = Config()
            cfg_auto.refiner.provider = "auto"

            with (
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn real CLI")),
            ):
                # 1. provider="auto" + CODEX_BIN + API key -> eligible for codex-cli probe and selects codex-cli
                self.assertTrue(config_mod.needs_codex_cli_auto_probe(cfg_auto, env=env_api))
                probed_ok = {"state": "chatgpt", "bin": str(fake_codex), "reason": ""}
                with mock.patch.object(
                    refiner_codex_cli, "resolve_codex_cli_status", return_value=probed_ok
                ):
                    snap = refiner.resolve_pipeline_snapshot(cfg_auto, env=env_api)
                self.assertEqual(snap.codex_cli_status, probed_ok)
                self.assertEqual(snap.provider, "codex-cli")
                creds = config_mod.resolve_credentials(cfg_auto, env=env_api)
                self.assertEqual(
                    config_mod.select_refiner_provider(
                        cfg_auto,
                        creds,
                        env=env_api,
                        oauth_status={"exists": False, "connected": False, "status": "not_configured"},
                        codex_cli_status=probed_ok,
                    ),
                    "codex-cli",
                )

                # When codex-cli is not logged in, auto falls through to API key and shows agy opt-in tip
                with mock.patch.object(
                    refiner_codex_cli,
                    "resolve_codex_cli_status",
                    return_value={"state": "not_logged_in", "bin": str(fake_codex), "reason": ""},
                ):
                    snap_api = refiner.resolve_pipeline_snapshot(cfg_auto, env=env_api)
                self.assertEqual(snap_api.provider, "openrouter")
                pipe_api = snap_api.explain(cfg_auto, env_api)
                agy_tip = cli_common._format_agy_opt_in_tip(pipe_api, cfg=cfg_auto, env=env_api)
                self.assertIsNotNone(agy_tip)
                assert agy_tip is not None
                self.assertIn('provider = "agy"', agy_tip)

                # 2. ChatGPT OAuth priority & fail-closed lock on abnormal OAuth state remain intact
                oauth_connected = {
                    "exists": True,
                    "connected": True,
                    "status": "connected",
                    "permissions_ok": True,
                    "has_required_scope": True,
                }
                self.assertEqual(
                    config_mod.select_refiner_provider(
                        cfg_auto, creds, env=env_api, oauth_status=oauth_connected, codex_cli_status=probed_ok
                    ),
                    "chatgpt",
                )
                pipe_oauth = config_mod.explain_pipeline_selection(
                    cfg_auto, env=env_api, oauth_status=oauth_connected, codex_cli_status=probed_ok
                )
                self.assertIn("codex-cli", pipe_oauth["refiner"]["alternatives"])
                oauth_reauth = {
                    "exists": True,
                    "connected": False,
                    "status": "reauth_required",
                    "permissions_ok": True,
                }
                self.assertEqual(
                    config_mod.select_refiner_provider(
                        cfg_auto, creds, env=env_api, oauth_status=oauth_reauth, codex_cli_status=probed_ok
                    ),
                    "chatgpt",
                )

                # 3. Explicit codex-cli and agy with safe .exe succeed in snapshot, create_refiner & doctor
                for prov, cls in (("codex-cli", refiner_codex_cli.CodexCliRefiner), ("agy", refiner_agy.AgyRefiner)):
                    cfg_exp = Config()
                    cfg_exp.refiner.provider = prov
                    with mock.patch.object(
                        refiner_codex_cli, "resolve_codex_cli_status", return_value=probed_ok
                    ):
                        exp_snap = refiner.resolve_pipeline_snapshot(cfg_exp, env=env_api)
                    self.assertEqual(exp_snap.provider, prov)
                    exp_pipe = exp_snap.explain(cfg_exp, env_api)
                    self.assertTrue(exp_pipe["refiner"]["ready"])
                    ref_obj = refiner.create_refiner(cfg_exp, creds, env=env_api, runtime_dir=Path(td))
                    try:
                        self.assertIsInstance(ref_obj, cls)
                    finally:
                        ref_obj.close()

                    doc_st = cli_doctor._DoctorState(
                        cfg=cfg_exp,
                        env=dict(env_api),
                        creds=creds,
                        rt_dir=Path(td),
                        as_json=True,
                        all_secrets=(),
                        pipeline=exp_pipe,
                        oauth_status=exp_snap.oauth_status,
                        codex_cli_status=exp_snap.codex_cli_status,
                        raw_ref_prov=prov,
                        resolved_ref_prov=prov,
                        asr_is_single_hop=False,
                    )
                    cli_doctor._doctor_check_refiner(doc_st)
                    self.assertNotIn("refiner", doc_st.failed_sections)
                    self.assertTrue(doc_st.ref_ping_needed)
                    self.assertTrue(any(f"[refiner]   OK {prov}" in ln for ln in doc_st.lines_out))

                # 4. Explicit unsafe .bat paths still fail closed on create_refiner & doctor
                env_bad = {**env_api, "CODEX_BIN": str(bad_bat), "AGY_BIN": str(bad_bat)}
                for prov in ("codex-cli", "agy"):
                    cfg_bad = Config()
                    cfg_bad.refiner.provider = prov
                    bad_snap = refiner.resolve_pipeline_snapshot(cfg_bad, env=env_bad)
                    bad_pipe = bad_snap.explain(cfg_bad, env_bad)
                    self.assertFalse(bad_pipe["refiner"]["ready"])
                    with self.assertRaises(config_mod.ConfigError) as cm:
                        refiner.create_refiner(cfg_bad, creds, env=env_bad)
                    self.assertIn("unsafe CLI entry", str(cm.exception))
                    self.assertIn("BatBadBut", str(cm.exception))

                    bad_doc = cli_doctor._DoctorState(
                        cfg=cfg_bad,
                        env=dict(env_bad),
                        creds=creds,
                        rt_dir=Path(td),
                        as_json=True,
                        all_secrets=(),
                        pipeline=bad_pipe,
                        oauth_status=bad_snap.oauth_status,
                        codex_cli_status=bad_snap.codex_cli_status,
                        raw_ref_prov=prov,
                        resolved_ref_prov=prov,
                        asr_is_single_hop=False,
                    )
                    cli_doctor._doctor_check_refiner(bad_doc)
                    self.assertIn("refiner", bad_doc.failed_sections)
                    self.assertFalse(bad_doc.ref_ping_needed)
                    self.assertTrue(any("BatBadBut" in ln for ln in bad_doc.lines_out))

                # 5. Relative paths (missing or existing in CWD) fail closed and NEVER fall back to paid API
                cwd_dir = Path(td) / "cwd_trap"
                cwd_dir.mkdir()
                (cwd_dir / "codex.exe").write_bytes(b"MZ-cwd-trap")
                (cwd_dir / "agy.exe").write_bytes(b"MZ-cwd-trap")
                orig_cwd = os.getcwd()
                try:
                    os.chdir(cwd_dir)
                    for rel_target in ("./missing.exe", "bin/missing.cmd", "./missing", "codex.exe", "C:codex.exe"):
                        with self.subTest(rel_target=rel_target):
                            rel_env = {
                                "AGENT_VOICE_INPUT_HOME": td,
                                "HOME": td,
                                "USERPROFILE": td,
                                "PATH": "",
                                "OPENAI_API_KEY": "dummy-openai",
                                "CODEX_BIN": rel_target,
                            }
                            c_bin, c_err = config_mod.inspect_codex_bin(rel_env)
                            self.assertIsNone(c_bin)
                            self.assertIsNotNone(c_err)
                            assert c_err is not None
                            self.assertIn("non-absolute", c_err)

                            st_rel = refiner_codex_cli.resolve_codex_cli_status(cfg_auto, env=rel_env)
                            self.assertIsNotNone(st_rel)
                            assert st_rel is not None
                            self.assertEqual(st_rel["state"], "error")
                            self.assertIn("non-absolute", st_rel["reason"])

                            snap_rel = refiner.resolve_pipeline_snapshot(cfg_auto, env=rel_env)
                            self.assertEqual(snap_rel.provider, "codex-cli")
                            with self.assertRaises(config_mod.ConfigError) as cm_rel:
                                refiner.create_refiner(cfg_auto, env=rel_env)
                            self.assertIn("non-absolute", str(cm_rel.exception))

                    # Existing CWD agy.exe rejected for explicit agy, while auto preserves explicit opt-in contract
                    rel_agy_env = {
                        "AGENT_VOICE_INPUT_HOME": td,
                        "HOME": td,
                        "USERPROFILE": td,
                        "PATH": "",
                        "OPENAI_API_KEY": "dummy-openai",
                        "AGY_BIN": "agy.exe",
                    }
                    a_bin, a_err = config_mod.inspect_agy_bin(rel_agy_env)
                    self.assertIsNone(a_bin)
                    self.assertIsNotNone(a_err)
                    assert a_err is not None
                    self.assertIn("non-absolute", a_err)
                    cfg_agy = Config()
                    cfg_agy.refiner.provider = "agy"
                    with self.assertRaises(config_mod.ConfigError) as cm_agy:
                        refiner.create_refiner(cfg_agy, env=rel_agy_env)
                    self.assertIn("non-absolute", str(cm_agy.exception))
                    # Under auto (without CODEX_BIN), unrelated AGY_BIN does not break explicit opt-in routing
                    self.assertEqual(
                        config_mod.select_refiner_provider(
                            cfg_auto,
                            config_mod.resolve_credentials(cfg_auto, rel_agy_env),
                            env=rel_agy_env,
                            oauth_status={"exists": False, "connected": False, "status": "not_configured"},
                        ),
                        "openai",
                    )
                    config_mod.validate_local_cli_refiner_config(cfg_auto, env=rel_agy_env)
                finally:
                    os.chdir(orig_cwd)

    def test_windows_m3_once_allows_safe_local_cli_and_blocks_unsafe_bat(self) -> None:
        class _FakeAsr:
            provider_name = "openai"

            def transcribe(self, _wav: bytes, **_kw: object) -> object:
                from agent_voice_input.llm_common import AsrResult

                return AsrResult(
                    text="raw speech draft", provider="openai", model="gpt-transcribe", latency_ms=10
                )

            def close(self) -> None:
                return None

        for ref_prov, ref_cls in (("agy", refiner_agy.AgyRefiner), ("codex-cli", refiner_codex_cli.CodexCliRefiner)):
            with self.subTest(refiner=ref_prov):
                with tempfile.TemporaryDirectory(prefix="avi-win-once-m3-") as td:
                    app_home = Path(td) / "home"
                    rt_dir = Path(td) / "rt"
                    app_home.mkdir()
                    fake_bin = Path(td) / f"{ref_prov.replace('-', '_')}.exe"
                    fake_bin.write_bytes(b"MZ-safe-cli")
                    bad_bat = Path(td) / "bad.bat"
                    bad_bat.write_text("@echo off\r\n", encoding="ascii")
                    wav_path = Path(td) / "sample.wav"
                    wav_path.write_bytes(
                        audio_proc.pack_pcm16_mono_wav(struct.pack("<h", 4000) * 12000, sample_rate=16000)
                    )
                    cfg_path = app_home / "config.toml"
                    cfg_path.write_text(
                        f'[asr]\nprovider = "openai"\n\n[refiner]\nprovider = "{ref_prov}"\n',
                        encoding="utf-8",
                    )
                    bin_var = "AGY_BIN" if ref_prov == "agy" else "CODEX_BIN"
                    safe_env = {
                        "AGENT_VOICE_INPUT_HOME": str(app_home),
                        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                        "HOME": str(td),
                        "USERPROFILE": str(td),
                        "OPENAI_API_KEY": "dummy-openai",
                        bin_var: str(fake_bin),
                    }
                    bad_env = {**safe_env, bin_var: str(bad_bat)}

                    # 1. Safe .exe runs cleanly through cli once --file --dry-run
                    out_buf = io.StringIO()
                    err_buf = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, safe_env, clear=True),
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(
                            refiner_codex_cli,
                            "resolve_codex_cli_status",
                            return_value={"state": "chatgpt", "bin": str(fake_bin), "reason": ""},
                        ),
                        mock.patch.object(daemon_pipeline, "create_asr_provider", return_value=_FakeAsr()),
                        mock.patch.object(
                            ref_cls,
                            "refine",
                            return_value=refiner_core.RefinerResult(
                                text="refined output", provider=ref_prov, model="test-model", latency_ms=10
                            ),
                        ),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn real CLI")),
                        mock.patch("sys.stdout", out_buf),
                        mock.patch("sys.stderr", err_buf),
                    ):
                        rc = cli.main(["once", "--config", str(cfg_path), "--file", str(wav_path), "--dry-run"])
                    self.assertEqual(rc, 0, err_buf.getvalue())
                    self.assertIn("refined output", out_buf.getvalue())

                    # 2. Explicit unsafe .bat fails closed with exit code 2 / ConfigError
                    err_bad = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, bad_env, clear=True),
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(daemon_pipeline, "create_asr_provider", return_value=_FakeAsr()),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                        mock.patch("sys.stderr", err_bad),
                    ):
                        rc_bad = cli.main(["once", "--config", str(cfg_path), "--file", str(wav_path), "--dry-run"])
                    self.assertEqual(rc_bad, 2)
                    self.assertIn("BatBadBut", err_bad.getvalue())

                    # 3. Live `once --dry-run` with unsafe .bat fails BEFORE create_platform / start_recording
                    err_live = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, bad_env, clear=True),
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(
                            daemon,
                            "create_platform",
                            side_effect=AssertionError("must not create platform or start recording"),
                        ) as mock_plat,
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                        mock.patch("sys.stderr", err_live),
                    ):
                        rc_live = cli.main(["once", "--config", str(cfg_path), "--dry-run"])
                    self.assertEqual(rc_live, 2)
                    self.assertIn("BatBadBut", err_live.getvalue())
                    mock_plat.assert_not_called()

                    cfg_direct = Config()
                    cfg_direct.asr.provider = "openai"
                    cfg_direct.refiner.provider = ref_prov
                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(daemon_pipeline, "create_asr_provider", return_value=_FakeAsr()),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                    ):
                        with self.assertRaises(config_mod.ConfigError) as cm:
                            daemon_pipeline.run_pipeline_once(wav_path.read_bytes(), cfg=cfg_direct, env=bad_env)
                    self.assertIn("BatBadBut", str(cm.exception))

    def test_windows_m3_restart_start_daemon_allow_safe_local_cli_and_block_unsafe_bat(self) -> None:
        class _StubPlatform:
            def start_hotkey_listener(self, *_a: object, **_kw: object) -> None:
                return None

            def close(self, **_kw: object) -> None:
                return None

        for ref_prov, ref_cls in (("agy", refiner_agy.AgyRefiner), ("codex-cli", refiner_codex_cli.CodexCliRefiner)):
            with self.subTest(refiner=ref_prov):
                with tempfile.TemporaryDirectory(prefix="avi-win-restart-m3-") as td:
                    app_home = Path(td) / "home"
                    rt_dir = Path(td) / "rt"
                    app_home.mkdir()
                    rt_dir.mkdir()
                    fake_bin = Path(td) / f"{ref_prov.replace('-', '_')}.exe"
                    fake_bin.write_bytes(b"MZ-safe-cli")
                    bad_bat = Path(td) / "bad.bat"
                    bad_bat.write_text("@echo off\r\n", encoding="ascii")
                    cfg_path = app_home / "config.toml"
                    cfg_path.write_text(
                        f'[asr]\nprovider = "openai"\n\n[refiner]\nprovider = "{ref_prov}"\n',
                        encoding="utf-8",
                    )
                    bin_var = "AGY_BIN" if ref_prov == "agy" else "CODEX_BIN"
                    safe_env = {
                        "AGENT_VOICE_INPUT_HOME": str(app_home),
                        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                        "HOME": str(td),
                        "USERPROFILE": str(td),
                        "OPENAI_API_KEY": "dummy-openai",
                        bin_var: str(fake_bin),
                    }
                    bad_env = {**safe_env, bin_var: str(bad_bat)}

                    # 1. restart proceeds past config load and invokes busy-guard + stop + start
                    with (
                        mock.patch.dict(os.environ, safe_env, clear=True),
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(
                            control_ipc, "_inspect_daemon_lock_holder", return_value=(True, 4242)
                        ),
                        mock.patch.object(cli_run, "_guard_restart_if_busy", return_value=0) as mock_guard,
                        mock.patch.object(cli_run, "_cmd_stop", return_value=0) as mock_stop,
                        mock.patch.object(cli_run, "_cmd_start", return_value=0) as mock_start,
                        mock.patch.object(cli_run, "_wait_daemon_lock_free", return_value=True),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn subprocess")),
                    ):
                        rc_restart = cli.main(["restart", "--config", str(cfg_path)])
                    self.assertEqual(rc_restart, 0)
                    mock_guard.assert_called_once()
                    mock_stop.assert_called_once()
                    mock_start.assert_called_once()

                    # 1b. Unsafe .bat blocks restart & start BEFORE stopping running daemon or spawning child
                    err_rst_bad = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, bad_env, clear=True),
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(cli_run, "_guard_restart_if_busy", return_value=0) as mock_guard_bad,
                        mock.patch.object(cli_run, "_cmd_stop", return_value=0) as mock_stop_bad,
                        mock.patch.object(cli_run, "_cmd_start", return_value=0) as mock_start_bad,
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                        mock.patch("sys.stderr", err_rst_bad),
                    ):
                        rc_rst_bad = cli.main(["restart", "--config", str(cfg_path)])
                    self.assertEqual(rc_rst_bad, 2)
                    self.assertIn("BatBadBut", err_rst_bad.getvalue())
                    mock_guard_bad.assert_not_called()
                    mock_stop_bad.assert_not_called()
                    mock_start_bad.assert_not_called()

                    err_start_bad = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, bad_env, clear=True),
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl") as mock_acl_bad,
                        mock.patch.object(
                            config_mod,
                            "ensure_secure_dir",
                            side_effect=AssertionError("must not touch runtime dir ACL before CLI validation"),
                        ) as mock_ensure_dir_bad,
                        mock.patch.object(
                            cli_run._os_compat,
                            "spawn_detached_daemon",
                            side_effect=AssertionError("must not spawn child daemon"),
                        ) as mock_spawn_bad,
                        mock.patch("sys.stderr", err_start_bad),
                    ):
                        rc_start_bad = cli.main(["start", "--config", str(cfg_path)])
                    self.assertEqual(rc_start_bad, 2)
                    self.assertIn("BatBadBut", err_start_bad.getvalue())
                    mock_ensure_dir_bad.assert_not_called()
                    mock_acl_bad.assert_not_called()
                    mock_spawn_bad.assert_not_called()

                    # 2. start proceeds to spawn_detached_daemon on native Windows
                    running_status = {
                        "ok": True,
                        "pid": 4242,
                        "state": "idle",
                        "version": "0.26.4",
                        "shim_ok": True,
                    }
                    out_start = io.StringIO()
                    err_start = io.StringIO()
                    with ExitStack() as stack:
                        for cm in (
                            mock.patch.dict(os.environ, safe_env, clear=True),
                            mock.patch.object(sys, "platform", "win32"),
                            mock.patch.object(_os_compat, "is_windows", return_value=True),
                            mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                            mock.patch.object(_os_compat, "harden_private_acl"),
                            mock.patch.object(platform_windows, "detect_windows_bridge_hotkey_conflicts", return_value=[]),
                            mock.patch.object(
                                refiner_codex_cli,
                                "resolve_codex_cli_status",
                                return_value={"state": "chatgpt", "bin": str(fake_bin), "reason": ""},
                            ),
                            mock.patch.object(
                                control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}
                            ),
                            mock.patch.object(control_ipc, "send_control_command", return_value=running_status),
                            mock.patch.object(cli_common, "_format_integrate_tip_lines", return_value=[]),
                            mock.patch("agent_voice_input.cli_ping._run_startup_preflight_ping", return_value=[]),
                            mock.patch("sys.stdout", out_start),
                            mock.patch("sys.stderr", err_start),
                        ):
                            stack.enter_context(cm)
                        mock_spawn = stack.enter_context(
                            mock.patch.object(
                                cli_run._os_compat,
                                "spawn_detached_daemon",
                                return_value=types.SimpleNamespace(pid=4242, poll=lambda: None),
                            )
                        )
                        rc_start = cli.main(["start", "--config", str(cfg_path)])
                    self.assertEqual(rc_start, 0, err_start.getvalue() + out_start.getvalue())
                    mock_spawn.assert_called_once()

                    # 3. Direct VoiceInputDaemon() initializes local CLI refiner with safe .exe
                    cfg_direct = Config()
                    cfg_direct.asr.provider = "openai"
                    cfg_direct.refiner.provider = ref_prov
                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(
                            refiner_codex_cli,
                            "resolve_codex_cli_status",
                            return_value={"state": "chatgpt", "bin": str(fake_bin), "reason": ""},
                        ),
                        mock.patch.object(daemon, "create_platform", return_value=_StubPlatform()),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn subprocess")),
                    ):
                        d_ok = daemon.VoiceInputDaemon(cfg_direct, env=safe_env, runtime_dir=rt_dir)
                        try:
                            self.assertIsInstance(d_ok.refiner, ref_cls)
                        finally:
                            d_ok.close()

                    # 4. Unsafe .bat still fails closed in VoiceInputDaemon() and cli daemon
                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(daemon, "create_platform", return_value=_StubPlatform()),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                    ):
                        with self.assertRaises(config_mod.ConfigError) as cm:
                            daemon.VoiceInputDaemon(cfg_direct, env=bad_env, runtime_dir=rt_dir)
                    self.assertIn("BatBadBut", str(cm.exception))

                    err_daemon = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, bad_env, clear=True),
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(daemon, "create_platform", return_value=_StubPlatform()),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                        mock.patch("sys.stderr", err_daemon),
                    ):
                        rc_daemon = cli.main(["daemon", "--config", str(cfg_path)])
                    self.assertEqual(rc_daemon, 2)
                    self.assertIn("BatBadBut", err_daemon.getvalue())

    def test_windows_m3_doctor_two_stage_local_cli_ready_missing_and_unsafe_bat(self) -> None:
        fake_host = {
            "powershell_ok": True,
            "powershell_exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "ps_version": "5.1.19041",
            "winmm_devs": 1,
            "wasapi_ok": True,
            "fg_process": "WindowsTerminal",
            "fg_title": "PowerShell",
            "bridge_conflicts": [],
        }
        for ref_prov in ("agy", "codex-cli"):
            with self.subTest(refiner=ref_prov):
                with tempfile.TemporaryDirectory(prefix="avi-win-doc-m3-") as td:
                    app_home = Path(td) / "home"
                    rt_dir = Path(td) / "rt"
                    app_home.mkdir()
                    rt_dir.mkdir()
                    fake_bin = Path(td) / f"{ref_prov.replace('-', '_')}.exe"
                    fake_bin.write_bytes(b"MZ-safe-cli")
                    bad_bat = Path(td) / "bad.bat"
                    bad_bat.write_text("@echo off\r\n", encoding="ascii")
                    bin_var = "AGY_BIN" if ref_prov == "agy" else "CODEX_BIN"
                    base_env = {
                        "AGENT_VOICE_INPUT_HOME": str(app_home),
                        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                        "OPENAI_API_KEY": "dummy-openai",
                        "PATH": "",
                    }
                    cfg = Config()
                    cfg.asr.provider = "openai"
                    cfg.refiner.provider = ref_prov

                    # 1. Safe .exe -> doctor passes (exit 0) and recommends start
                    ok_buf = io.StringIO()
                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                        mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                        mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                        mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                        mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                        mock.patch.object(
                            refiner_codex_cli,
                            "resolve_codex_cli_status",
                            return_value={"state": "chatgpt", "bin": str(fake_bin), "reason": ""},
                        ),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn real CLI")),
                        mock.patch("sys.stdout", ok_buf),
                    ):
                        rc_ok = cli_doctor._cmd_doctor(cfg, {**base_env, bin_var: str(fake_bin)}, ping=False, as_json=False)
                    self.assertEqual(rc_ok, 0, ok_buf.getvalue())
                    self.assertIn(f"[refiner]   OK {ref_prov}", ok_buf.getvalue())
                    self.assertIn("agent-voice-input start", ok_buf.getvalue())

                    # 2. Missing CLI -> doctor fails with not-found guidance (never pre-M3 unsupported message)
                    miss_buf = io.StringIO()
                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                        mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                        mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                        mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                        mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                        mock.patch.object(
                            refiner_codex_cli,
                            "resolve_codex_cli_status",
                            return_value={"state": "missing_cli", "bin": "", "reason": "codex CLI not found"},
                        ),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn missing CLI")),
                        mock.patch("sys.stdout", miss_buf),
                    ):
                        rc_miss = cli_doctor._cmd_doctor(cfg, base_env, ping=False, as_json=False)
                    self.assertEqual(rc_miss, 1)
                    miss_out = miss_buf.getvalue()
                    self.assertIn(f"[refiner]   FAIL {ref_prov}", miss_out)
                    self.assertIn("not found in PATH", miss_out)
                    self.assertNotIn("M3", miss_out)

                    # 3. Explicit unsafe .bat -> doctor fails closed with BatBadBut diagnostic and never suggests start
                    bad_buf = io.StringIO()
                    bad_human = io.StringIO()
                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                        mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                        mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                        mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                        mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                        mock.patch("sys.stdout", bad_buf),
                    ):
                        rc_bad = cli_doctor._cmd_doctor(cfg, {**base_env, bin_var: str(bad_bat)}, ping=False, as_json=True)
                    self.assertEqual(rc_bad, 1)
                    bad_report = json.loads(bad_buf.getvalue())
                    self.assertFalse(bad_report["ok"])
                    lines_joined = "\n".join(bad_report["lines"])
                    self.assertIn(f"[refiner]   FAIL {ref_prov}", lines_joined)
                    self.assertIn("BatBadBut", lines_joined)
                    next_lines = [ln for ln in bad_report["lines"] if ln.startswith("Next:")]
                    self.assertTrue(next_lines)
                    self.assertNotIn("agent-voice-input start", lines_joined)
                    self.assertNotIn("agent-voice-input restart", lines_joined)
                    self.assertTrue(
                        all(
                            "agent-voice-input start" not in fx and "agent-voice-input restart" not in fx
                            for fx in bad_report["fixes"]
                        )
                    )

                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                        mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                        mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                        mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                        mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                        mock.patch("sys.stdout", bad_human),
                    ):
                        rc_bad_h = cli_doctor._cmd_doctor(cfg, {**base_env, bin_var: str(bad_bat)}, ping=False, as_json=False)
                    self.assertEqual(rc_bad_h, 1)
                    bad_h_text = bad_human.getvalue()
                    bad_h_lines = bad_h_text.splitlines()
                    self.assertIn("BatBadBut", bad_h_text)
                    bad_h_next = [ln for ln in bad_h_lines if ln.startswith("Next:")]
                    bad_h_fix = [ln for ln in bad_h_lines if "Fix:" in ln]
                    self.assertTrue(bad_h_next and bad_h_fix)
                    self.assertNotIn("agent-voice-input start", bad_h_text)
                    self.assertNotIn("agent-voice-input restart", bad_h_text)

    def test_windows_m3_doctor_gemini_single_hop_and_init_agy_opt_in_tip(self) -> None:
        fake_host = {
            "powershell_ok": True,
            "powershell_exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "ps_version": "5.1.19041",
            "winmm_devs": 1,
            "wasapi_ok": True,
            "fg_process": "WindowsTerminal",
            "fg_title": "PowerShell",
            "bridge_conflicts": [],
        }
        for ref_prov in ("agy", "codex-cli"):
            with self.subTest(refiner=ref_prov):
                with tempfile.TemporaryDirectory(prefix="avi-win-doc-1hop-") as td:
                    app_home = Path(td) / "home"
                    rt_dir = Path(td) / "rt"
                    app_home.mkdir()
                    rt_dir.mkdir()
                    env = {
                        "AGENT_VOICE_INPUT_HOME": str(app_home),
                        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                        "GEMINI_API_KEY": "dummy-gemini",
                        "PATH": "",
                    }
                    cfg = Config()
                    cfg.asr.provider = "gemini"
                    cfg.refiner.provider = ref_prov
                    cfg.refiner.force_on_single_hop = False
                    json_buf = io.StringIO()
                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                        mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                        mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                        mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                        mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                        mock.patch.object(
                            refiner_codex_cli,
                            "resolve_codex_cli_status",
                            return_value={"state": "missing_cli", "bin": "", "reason": ""},
                        ),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn local CLI")),
                        mock.patch("sys.stdout", json_buf),
                    ):
                        rc = cli_doctor._cmd_doctor(cfg, env, ping=False, as_json=True)
                    self.assertEqual(rc, 0, json_buf.getvalue())
                    report = json.loads(json_buf.getvalue())
                    self.assertTrue(report["ok"])
                    self.assertTrue(report["pipeline"]["asr"]["single_hop"])
                    self.assertTrue(report["pipeline"]["refiner"]["bypassed"])
                    self.assertIn("[refiner]   bypassed", "\n".join(report["lines"]))

                    # Unsafe .bat under Gemini single-hop MUST match create_refiner() and fail closed (exit 1, not bypassed)
                    bad_bat = Path(td) / "bad.bat"
                    bad_bat.write_text("@echo off\r\n", encoding="ascii")
                    bin_var = "AGY_BIN" if ref_prov == "agy" else "CODEX_BIN"
                    bad_1hop_env = {**env, bin_var: str(bad_bat)}
                    bad_1hop_buf = io.StringIO()
                    with (
                        mock.patch.object(sys, "platform", "win32"),
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(_os_compat, "harden_private_acl"),
                        mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                        mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                        mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                        mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                        mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                        mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                        mock.patch("sys.stdout", bad_1hop_buf),
                    ):
                        rc_bad_1hop = cli_doctor._cmd_doctor(cfg, bad_1hop_env, ping=False, as_json=True)
                        with self.assertRaises(config_mod.ConfigError):
                            refiner.create_refiner(cfg, env=bad_1hop_env)
                    self.assertEqual(rc_bad_1hop, 1, bad_1hop_buf.getvalue())
                    bad_1hop_rep = json.loads(bad_1hop_buf.getvalue())
                    self.assertFalse(bad_1hop_rep["ok"])
                    self.assertFalse(bad_1hop_rep["refiner"]["bypassed"])
                    self.assertFalse(bad_1hop_rep["pipeline"]["refiner"]["bypassed"])
                    bad_1hop_lines = "\n".join(bad_1hop_rep["lines"])
                    self.assertIn("BatBadBut", bad_1hop_lines)
                    next_1hop = [ln for ln in bad_1hop_rep["lines"] if ln.startswith("Next:")]
                    self.assertTrue(next_1hop)
                    self.assertNotIn("agent-voice-input start", bad_1hop_lines)
                    self.assertNotIn("agent-voice-input restart", bad_1hop_lines)
                    self.assertTrue(
                        all(
                            "agent-voice-input start" not in fx and "agent-voice-input restart" not in fx
                            for fx in bad_1hop_rep["fixes"]
                        )
                    )

        # Also verify Gemini single-hop with refiner.provider="auto" + unsafe CODEX_BIN matches create_refiner()
        with tempfile.TemporaryDirectory(prefix="avi-win-doc-1hop-auto-") as td:
            app_home = Path(td) / "home"
            rt_dir = Path(td) / "rt"
            app_home.mkdir()
            rt_dir.mkdir()
            bad_bat = Path(td) / "bad.bat"
            bad_bat.write_text("@echo off\r\n", encoding="ascii")
            env_auto_1hop = {
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "HOME": str(td),
                "USERPROFILE": str(td),
                "GEMINI_API_KEY": "dummy-gemini",
                "CODEX_BIN": str(bad_bat),
                "PATH": "",
            }
            cfg_auto_1hop = Config()
            cfg_auto_1hop.asr.provider = "gemini"
            cfg_auto_1hop.refiner.provider = "auto"
            cfg_auto_1hop.refiner.force_on_single_hop = False
            buf_auto_1hop = io.StringIO()
            with (
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                mock.patch("sys.stdout", buf_auto_1hop),
            ):
                rc_auto_1hop = cli_doctor._cmd_doctor(cfg_auto_1hop, env_auto_1hop, ping=False, as_json=True)
                with self.assertRaises(config_mod.ConfigError):
                    refiner.create_refiner(cfg_auto_1hop, env=env_auto_1hop)
            self.assertEqual(rc_auto_1hop, 1, buf_auto_1hop.getvalue())
            auto_1hop_rep = json.loads(buf_auto_1hop.getvalue())
            self.assertFalse(auto_1hop_rep["ok"])
            self.assertFalse(auto_1hop_rep["refiner"]["bypassed"])
            self.assertFalse(auto_1hop_rep["pipeline"]["refiner"]["bypassed"])
            self.assertIn("BatBadBut", "\n".join(auto_1hop_rep["lines"]))

        # Verify init surfaces agy opt-in tip (when AGY_BIN exists), agy hint (when auto -> off),
        # and explicit security error (never "agy CLI not found") when AGY_BIN is unsafe on Windows
        with tempfile.TemporaryDirectory(prefix="avi-win-init-agy-") as td:
            local_app = Path(td) / "LocalAppData"
            local_app.mkdir()
            fake_agy = Path(td) / "agy.exe"
            fake_agy.write_bytes(b"MZ-safe-agy")
            bad_bat = Path(td) / "bad.bat"
            bad_bat.write_text("@echo off\r\n", encoding="ascii")
            base_env = {
                "LOCALAPPDATA": str(local_app),
                "USERPROFILE": td,
                "HOME": td,
                "PATH": "",
                "DOUBAO_SPEECH_API_KEY": "dummy-doubao",
            }
            with (
                _without_os_fchmod(),
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                mock.patch.object(refiner_codex_cli, "resolve_codex_cli_status", return_value=None),
            ):
                buf_with_agy = io.StringIO()
                with mock.patch("sys.stdout", buf_with_agy):
                    rc_a = cli_setup._cmd_init(env={**base_env, "AGY_BIN": str(fake_agy)})
                self.assertEqual(rc_a, 0)
                self.assertIn("local 'agy' CLI detected", buf_with_agy.getvalue())

                buf_no_agy = io.StringIO()
                with mock.patch("sys.stdout", buf_no_agy):
                    rc_b = cli_setup._cmd_init(env=base_env)
                self.assertEqual(rc_b, 0)
                self.assertIn('set refiner.provider = "agy" explicitly', buf_no_agy.getvalue())

                # Unsafe AGY_BIN with explicit --refiner agy -> reports security error, never "agy CLI not found" or "ready out of the box"
                buf_bad_agy = io.StringIO()
                with mock.patch("sys.stdout", buf_bad_agy):
                    rc_c = cli_setup._cmd_init(
                        env={**base_env, "AGY_BIN": str(bad_bat)},
                        refiner_provider="agy",
                        force=True,
                    )
                self.assertEqual(rc_c, 0)
                bad_agy_out = buf_bad_agy.getvalue()
                self.assertIn("unsafe AGY_BIN", bad_agy_out)
                self.assertIn("BatBadBut", bad_agy_out)
                self.assertNotIn("agy CLI not found", bad_agy_out)
                self.assertNotIn("ready out of the box", bad_agy_out)

                # Unsafe AGY_BIN when ASR is not ready yet also reports security error (not "agy CLI not found")
                no_asr_env = {k: v for k, v in base_env.items() if k != "DOUBAO_SPEECH_API_KEY"}
                buf_bad_agy_no_asr = io.StringIO()
                with mock.patch("sys.stdout", buf_bad_agy_no_asr):
                    rc_d = cli_setup._cmd_init(
                        env={**no_asr_env, "AGY_BIN": str(bad_bat)},
                        refiner_provider="agy",
                        force=True,
                    )
                self.assertEqual(rc_d, 0)
                bad_agy_no_asr_out = buf_bad_agy_no_asr.getvalue()
                self.assertIn("unsafe AGY_BIN", bad_agy_no_asr_out)
                self.assertIn("BatBadBut", bad_agy_no_asr_out)
                self.assertNotIn("agy CLI not found", bad_agy_no_asr_out)

                # Unsafe AGY_BIN under auto prints explicit warning without blocking auto
                buf_bad_agy_auto = io.StringIO()
                with mock.patch("sys.stdout", buf_bad_agy_auto):
                    rc_e = cli_setup._cmd_init(
                        env={**base_env, "AGY_BIN": str(bad_bat)},
                        refiner_provider="auto",
                        force=True,
                    )
                self.assertEqual(rc_e, 0)
                self.assertIn("AGY_BIN is unsafe", buf_bad_agy_auto.getvalue())
                self.assertIn("BatBadBut", buf_bad_agy_auto.getvalue())

    def test_windows_m3_doctor_unsafe_cli_suppresses_daemon_start_restart_all_states(self) -> None:
        fake_host = {
            "powershell_ok": True,
            "powershell_exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "ps_version": "5.1.19041",
            "winmm_devs": 1,
            "wasapi_ok": True,
            "fg_process": "WindowsTerminal",
            "fg_title": "PowerShell",
            "bridge_conflicts": [],
        }
        daemon_cases = (
            ("stopped", {"ok": False, "state": "stopped"}, None),
            ("unresponsive", {"ok": False, "state": "unresponsive", "pid": 4242, "error": "timeout"}, None),
            (
                "config_and_code_drift",
                {"ok": True, "pid": 4242, "state": "idle", "version": "0.1.0", "shim_ok": True},
                {
                    "running_version": "0.1.0",
                    "running_build_id": "old",
                    "drifted": True,
                    "reason": "daemon running old build",
                    "config_drift": True,
                    "config_drift_reason": "config.toml modified",
                },
            ),
            (
                "shim_failed",
                {
                    "ok": True,
                    "pid": 4242,
                    "state": "idle",
                    "version": "0.26.4",
                    "shim_ok": False,
                    "shim_error": "bridge disconnected",
                },
                {
                    "running_version": "0.26.4",
                    "running_build_id": "cur",
                    "drifted": False,
                    "reason": "",
                    "config_drift": False,
                    "config_drift_reason": "",
                },
            ),
        )
        with tempfile.TemporaryDirectory(prefix="avi-win-doc-daemon-") as td:
            app_home = Path(td) / "home"
            rt_dir = Path(td) / "rt"
            app_home.mkdir()
            rt_dir.mkdir()
            bad_bat = Path(td) / "bad.bat"
            bad_bat.write_text("@echo off\r\n", encoding="ascii")
            base_env = {
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "HOME": td,
                "USERPROFILE": td,
                "OPENAI_API_KEY": "dummy-openai",
                "CODEX_BIN": str(bad_bat),
                "PATH": "",
            }
            cfg = Config()
            cfg.asr.provider = "openai"
            cfg.refiner.provider = "codex-cli"

            for case_name, dst_payload, drift_payload in daemon_cases:
                for as_json in (True, False):
                    with self.subTest(case=case_name, as_json=as_json):
                        out_buf = io.StringIO()
                        patches = [
                            mock.patch.object(sys, "platform", "win32"),
                            mock.patch.object(_os_compat, "is_windows", return_value=True),
                            mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                            mock.patch.object(_os_compat, "harden_private_acl"),
                            mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                            mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                            mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                            mock.patch.object(control_ipc, "probe_daemon_status", return_value=dst_payload),
                            mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn .bat")),
                            mock.patch("sys.stdout", out_buf),
                        ]
                        if drift_payload is not None:
                            patches.append(
                                mock.patch.object(control_ipc, "describe_daemon_drift", return_value=drift_payload)
                            )
                        with ExitStack() as stack:
                            for p in patches:
                                stack.enter_context(p)
                            rc = cli_doctor._cmd_doctor(cfg, base_env, ping=False, as_json=as_json)
                        self.assertEqual(rc, 1)
                        raw_out = out_buf.getvalue()
                        if as_json:
                            rep = json.loads(raw_out)
                            self.assertFalse(rep["ok"])
                            all_lines = "\n".join(rep["lines"])
                            self.assertNotIn("agent-voice-input start", all_lines)
                            self.assertNotIn("agent-voice-input restart", all_lines)
                            self.assertTrue(
                                all(
                                    "agent-voice-input start" not in fx and "agent-voice-input restart" not in fx
                                    for fx in rep["fixes"]
                                ),
                                rep["fixes"],
                            )
                        else:
                            self.assertNotIn("agent-voice-input start", raw_out)
                            self.assertNotIn("agent-voice-input restart", raw_out)

    def test_windows_m3_unsafe_cli_paths_never_echo_raw_values_and_preserve_redact_baseline(self) -> None:
        fake_host = {
            "powershell_ok": True,
            "powershell_exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "ps_version": "5.1.19041",
            "winmm_devs": 1,
            "wasapi_ok": True,
            "fg_process": "WindowsTerminal",
            "fg_title": "PowerShell",
            "bridge_conflicts": [],
        }
        # Synthesize all sensitive strings via concatenation (zero real secrets; gitleaks-clean)
        empty_user_pw = "emptyUser" + "SynthPw7741"
        socks_pw = "socksFive" + "SynthPw8852"
        apos_user_pw = "aposUser" + "SynthPw4410"
        plus_scheme_pw = "plusScheme" + "SynthPw5521"
        plain_pw = "plainText" + "SecretPass9932"
        synth_api_key = "sk" + "-synthUnsafeCliKey987654321"
        synth_url_pass = "synthProxy" + "Pass9876"
        synth_env_secret = "customEnv" + "TokenVal4321"
        flag_pw = "curlFlag" + "SynthPw6610"
        dict_pw = "jsonDict" + "SynthPw3319"

        sensitive_cli_inputs = (
            ("http_empty_user", "http://:" + empty_user_pw + "@proxy.example:8080/codex", empty_user_pw),
            ("socks5_user", "socks5://user:" + socks_pw + "@proxy.example:1080/codex", socks_pw),
            ("https_apos_user", "https://o'connor:" + apos_user_pw + "@host/codex", apos_user_pw),
            ("plus_https", "+https://user:" + plus_scheme_pw + "@host/codex", plus_scheme_pw),
            ("plain_password", "my-secret-" + plain_pw, plain_pw),
        )

        # 1. Verify redact_secrets preserves baseline 7842e29 behavior with zero regressions
        self.assertEqual(
            config_mod.redact_secrets("-xhttps://user:" + flag_pw + "@host", {}),
            "-xhttps://user:[REDACTED]@host",
        )
        self.assertEqual(
            config_mod.redact_secrets(
                "{'url':'https://localhost:443','password':'" + dict_pw + "'}",
                {},
            ),
            "{'url':'https://localhost:443','password':'[REDACTED]'}",
        )
        benign_list = "['http://localhost:8080', 'alice@example.invalid']"
        self.assertEqual(config_mod.redact_secrets(benign_list, {}), benign_list)
        for benign in (
            r"C:\Users\alice\bin\codex.exe",
            r"C:\foo:bar@baz\codex.exe",
            '{"url": "http://127.0.0.1:8080", "email": "alice@example.invalid"}',
            "http://localhost:8080/v1/responses",
        ):
            self.assertEqual(config_mod.redact_secrets(benign, {}), benign)

        # 2. Direct formatter boundary fallback still redacts manually constructed unredacted unsafe_cli_error
        synth_url_bin = "https://alice:" + synth_url_pass + "@proxy.example.invalid/cli.exe"
        for prov, bad_val, needle in (
            ("agy", synth_url_bin, synth_url_pass),
            ("codex-cli", synth_api_key, synth_api_key),
        ):
            manual_pipe = {
                "asr": {"provider": "openai", "model": "gpt-transcribe", "ready": True},
                "refiner": {
                    "configured_provider": prov,
                    "provider": prov,
                    "model": "gemini-3.8-flash",
                    "ready": False,
                    "unsafe_cli_error": f"refusing non-absolute Windows CLI path: {bad_val}",
                },
            }
            rows_txt = "\n".join(cli_common._format_pipeline_rows(manual_pipe))
            self.assertNotIn(needle, rows_txt)
            self.assertIn("[REDACTED]", rows_txt)
            unready_row = (
                cli_setup._format_init_unready_refiner_row(
                    manual_pipe,
                    cfg=Config(),
                    creds=config_mod.ProviderCredentials(),
                )
                or ""
            )
            self.assertNotIn(needle, unready_row)
            self.assertIn("[REDACTED]", unready_row)

        # 3. End-to-end source-level no-echo verification across all sensitive CODEX_BIN / AGY_BIN inputs
        with tempfile.TemporaryDirectory(prefix="avi-win-noecho-cli-") as td:
            local_app = Path(td) / "LocalAppData"
            local_app.mkdir()
            rt_dir = Path(td) / "rt"
            rt_dir.mkdir()
            wav_path = Path(td) / "sample.wav"
            wav_path.write_bytes(
                audio_proc.pack_pcm16_mono_wav(struct.pack("<h", 4000) * 12000, sample_rate=16000)
            )
            base_env = {
                "LOCALAPPDATA": str(local_app),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "USERPROFILE": td,
                "HOME": td,
                "PATH": "",
            }
            with ExitStack() as stack:
                for cm in (
                    _without_os_fchmod(),
                    mock.patch.object(sys, "platform", "win32"),
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    mock.patch.object(_os_compat, "harden_private_acl"),
                    mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                    mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                    mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                    mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                    mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                    mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn unsafe CLI")),
                ):
                    stack.enter_context(cm)
                for label, bad_val, secret_needle in sensitive_cli_inputs:
                    # 3a. inspect_explicit_local_cli_bin + inspect_codex_bin / inspect_agy_bin
                    with self.subTest(stage="inspect_explicit", case=label):
                        res_p, res_err = local_cli.inspect_explicit_local_cli_bin(Path(bad_val), env=base_env)
                        self.assertIsNone(res_p)
                        self.assertIsNotNone(res_err)
                        assert res_err is not None
                        self.assertIn("non-absolute", res_err)
                        self.assertNotIn(bad_val, res_err)
                        self.assertNotIn(secret_needle, res_err)

                        c_p, c_err = config_mod.inspect_codex_bin({**base_env, "CODEX_BIN": bad_val})
                        self.assertIsNone(c_p)
                        self.assertIsNotNone(c_err)
                        assert c_err is not None
                        self.assertIn("non-absolute", c_err)
                        self.assertNotIn(bad_val, c_err)
                        self.assertNotIn(secret_needle, c_err)

                        a_p, a_err = config_mod.inspect_agy_bin({**base_env, "AGY_BIN": bad_val})
                        self.assertIsNone(a_p)
                        self.assertIsNotNone(a_err)
                        assert a_err is not None
                        self.assertIn("non-absolute", a_err)
                        self.assertNotIn(bad_val, a_err)
                        self.assertNotIn(secret_needle, a_err)

                    # 3b. resolve_codex_cli_status (via env CODEX_BIN and via explicit codex_bin arg)
                    cfg_codex = Config()
                    cfg_codex.asr.provider = "openai"
                    cfg_codex.refiner.provider = "codex-cli"
                    env_codex = {**base_env, "OPENAI_API_KEY": synth_env_secret, "CODEX_BIN": bad_val}
                    with self.subTest(stage="resolve_codex_cli_status", case=label):
                        st_env = refiner_codex_cli.resolve_codex_cli_status(cfg_codex, env_codex)
                        assert st_env is not None
                        self.assertEqual(st_env["state"], "error")
                        self.assertEqual(st_env["bin"], "")
                        self.assertIn("CODEX_BIN", st_env["reason"])
                        self.assertIn("non-absolute", st_env["reason"])
                        self.assertNotIn(bad_val, st_env["reason"])
                        self.assertNotIn(secret_needle, st_env["reason"])

                        st_arg = refiner_codex_cli.resolve_codex_cli_status(
                            cfg_codex, base_env, codex_bin=bad_val
                        )
                        assert st_arg is not None
                        self.assertEqual(st_arg["state"], "error")
                        self.assertEqual(st_arg["bin"], "")
                        self.assertIn("CODEX_BIN", st_arg["reason"])
                        self.assertIn("non-absolute", st_arg["reason"])
                        self.assertNotIn(bad_val, st_arg["reason"])
                        self.assertNotIn(secret_needle, st_arg["reason"])

                    # 3c. explain_pipeline_selection (codex-cli with None / probed / raw unredacted status, auto, agy)
                    with self.subTest(stage="explain_pipeline_selection", case=label):
                        raw_unredacted_st = {"state": "error", "bin": bad_val, "reason": bad_val}
                        for c_st in (None, st_env, raw_unredacted_st):
                            pipe = config_mod.explain_pipeline_selection(
                                cfg_codex, env=env_codex, codex_cli_status=c_st
                            )
                            ref_d = pipe["refiner"]
                            self.assertFalse(ref_d["ready"])
                            self.assertNotIn("codex_cli_bin", ref_d)
                            self.assertIn("CODEX_BIN", ref_d["reason"])
                            self.assertEqual(ref_d["unsafe_cli_var"], "CODEX_BIN")
                            self.assertIn("non-absolute", ref_d["unsafe_cli_error"])
                            pipe_json = json.dumps(pipe)
                            self.assertNotIn(bad_val, pipe_json)
                            self.assertNotIn(secret_needle, pipe_json)
                            self.assertNotIn(synth_env_secret, pipe_json)

                        cfg_auto = Config()
                        cfg_auto.asr.provider = "openai"
                        cfg_auto.refiner.provider = "auto"
                        pipe_auto = config_mod.explain_pipeline_selection(
                            cfg_auto, env=env_codex, codex_cli_status=raw_unredacted_st
                        )
                        self.assertEqual(pipe_auto["refiner"]["provider"], "codex-cli")
                        self.assertNotIn("codex_cli_bin", pipe_auto["refiner"])
                        self.assertNotIn(bad_val, json.dumps(pipe_auto))
                        self.assertNotIn(secret_needle, json.dumps(pipe_auto))

                        cfg_agy = Config()
                        cfg_agy.asr.provider = "openai"
                        cfg_agy.refiner.provider = "agy"
                        env_agy = {**base_env, "OPENAI_API_KEY": synth_env_secret, "AGY_BIN": bad_val}
                        pipe_agy = config_mod.explain_pipeline_selection(cfg_agy, env=env_agy)
                        self.assertFalse(pipe_agy["refiner"]["ready"])
                        self.assertIn("AGY_BIN", pipe_agy["refiner"]["reason"])
                        self.assertEqual(pipe_agy["refiner"]["unsafe_cli_var"], "AGY_BIN")
                        self.assertIn("non-absolute", pipe_agy["refiner"]["unsafe_cli_error"])
                        self.assertNotIn(bad_val, json.dumps(pipe_agy))
                        self.assertNotIn(secret_needle, json.dumps(pipe_agy))

                    # 3d. doctor (JSON + text) and start / restart / once for both CODEX_BIN and AGY_BIN
                    for ref_prov, bin_var in (("codex-cli", "CODEX_BIN"), ("agy", "AGY_BIN")):
                        case_env = {**base_env, "OPENAI_API_KEY": synth_env_secret, bin_var: bad_val}
                        cfg_doc = Config()
                        cfg_doc.asr.provider = "openai"
                        cfg_doc.refiner.provider = ref_prov
                        for as_json in (True, False):
                            with self.subTest(stage="doctor", case=label, refiner=ref_prov, as_json=as_json):
                                buf = io.StringIO()
                                with mock.patch("sys.stdout", buf):
                                    rc = cli_doctor._cmd_doctor(cfg_doc, case_env, ping=False, as_json=as_json)
                                self.assertEqual(rc, 1)
                                out = buf.getvalue()
                                self.assertIn(bin_var, out)
                                self.assertIn("non-absolute", out)
                                self.assertNotIn(bad_val, out)
                                self.assertNotIn(secret_needle, out)
                                self.assertNotIn(synth_env_secret, out)
                                if as_json:
                                    rep = json.loads(out)
                                    self.assertFalse(rep["ok"])
                                    rep_json = json.dumps(rep)
                                    self.assertNotIn(bad_val, rep_json)
                                    self.assertNotIn(secret_needle, rep_json)

                        cfg_file = Path(td) / f"cfg_{label}_{ref_prov}.toml"
                        cfg_file.write_text(
                            f'[asr]\nprovider = "openai"\n\n[refiner]\nprovider = "{ref_prov}"\n',
                            encoding="utf-8",
                        )
                        cli_cmds = (
                            ("start", ["start", "--config", str(cfg_file)]),
                            ("restart", ["restart", "--config", str(cfg_file)]),
                            ("once", ["once", "--config", str(cfg_file), "--file", str(wav_path)]),
                        )
                        for sub_name, argv in cli_cmds:
                            with self.subTest(stage=sub_name, case=label, refiner=ref_prov):
                                out_buf = io.StringIO()
                                err_buf = io.StringIO()
                                with (
                                    mock.patch.dict(os.environ, case_env, clear=True),
                                    mock.patch("sys.stdout", out_buf),
                                    mock.patch("sys.stderr", err_buf),
                                ):
                                    rc_cli = cli.main(argv)
                                self.assertEqual(rc_cli, 2)
                                combined = out_buf.getvalue() + "\n" + err_buf.getvalue()
                                self.assertIn(bin_var, combined)
                                self.assertIn("non-absolute", combined)
                                self.assertNotIn(bad_val, combined)
                                self.assertNotIn(secret_needle, combined)
                                self.assertNotIn(synth_env_secret, combined)

                # 3e. init: all 8 combinations (ASR ready vs unready x 4 refiner/env modes) across representative payloads
                init_matrix = (
                    ("agy", "AGY_BIN", sensitive_cli_inputs[0][1], sensitive_cli_inputs[0][2]),
                    ("codex-cli", "CODEX_BIN", sensitive_cli_inputs[1][1], sensitive_cli_inputs[1][2]),
                    ("auto", "CODEX_BIN", sensitive_cli_inputs[2][1], sensitive_cli_inputs[2][2]),
                    ("auto", "AGY_BIN", sensitive_cli_inputs[3][1], sensitive_cli_inputs[3][2]),
                    ("codex-cli", "CODEX_BIN", sensitive_cli_inputs[4][1], sensitive_cli_inputs[4][2]),
                    ("agy", "AGY_BIN", sensitive_cli_inputs[4][1], sensitive_cli_inputs[4][2]),
                )
                for asr_ready in (True, False):
                    for ref_prov, bin_var, bad_val, secret_needle in init_matrix:
                        with self.subTest(stage="init", asr_ready=asr_ready, refiner=ref_prov, bin_var=bin_var):
                            case_env = {**base_env, bin_var: bad_val}
                            if asr_ready:
                                case_env["OPENAI_API_KEY"] = synth_env_secret
                            buf = io.StringIO()
                            with mock.patch("sys.stdout", buf):
                                rc = cli_setup._cmd_init(env=case_env, refiner_provider=ref_prov, force=True)
                            self.assertEqual(rc, 0)
                            out = buf.getvalue()
                            self.assertIn(bin_var, out)
                            self.assertIn("non-absolute", out)
                            self.assertNotIn(bad_val, out)
                            self.assertNotIn(secret_needle, out)
                            self.assertNotIn(synth_env_secret, out)

    def test_windows_m3_node_exe_permission_error_fails_closed_without_path_echo(self) -> None:
        fake_host = {
            "powershell_ok": True,
            "powershell_exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "ps_version": "5.1.19041",
            "winmm_devs": 1,
            "wasapi_ok": True,
            "fg_process": "WindowsTerminal",
            "fg_title": "PowerShell",
            "bridge_conflicts": [],
        }
        cli_secret_tag = "CliDir" + "SynthToken8123"
        path_secret_tag = "PathNode" + "SynthToken9412"
        synth_openai_key = "synthOpenAI" + "NodePermKey5510"

        with tempfile.TemporaryDirectory(prefix="avi-win-node-perm-") as td:
            local_app = Path(td) / "LocalAppData"
            rt_dir = Path(td) / "rt"
            cli_dir = Path(td) / cli_secret_tag
            path_node_dir = Path(td) / path_secret_tag
            local_app.mkdir()
            rt_dir.mkdir()
            cli_dir.mkdir()
            path_node_dir.mkdir()

            entry_js = cli_dir / "entry.js"
            entry_js.write_text("console.log('ok');\n", encoding="ascii")

            npm_target = cli_dir / "node_modules" / "demo-cli" / "bin" / "cli.js"
            npm_target.parent.mkdir(parents=True)
            npm_target.write_text("console.log('ok');\n", encoding="ascii")
            npm_cmd = cli_dir / "demo.cmd"
            npm_cmd.write_text(
                '@ECHO off\r\n"%~dp0\\node.exe"  "%~dp0\\node_modules\\demo-cli\\bin\\cli.js" %*\r\n',
                encoding="ascii",
            )

            base_env = {
                "LOCALAPPDATA": str(local_app),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "USERPROFILE": td,
                "HOME": td,
                "OPENAI_API_KEY": synth_openai_key,
            }
            real_os_stat = os.stat

            for entry_kind, entry_path in (("js", entry_js), ("cmd", npm_cmd)):
                for ref_prov, bin_var in (("codex-cli", "CODEX_BIN"), ("agy", "AGY_BIN")):
                    cfg_file = Path(td) / f"cfg_{entry_kind}_{ref_prov}.toml"
                    cfg_file.write_text(
                        f'[asr]\nprovider = "openai"\n\n[refiner]\nprovider = "{ref_prov}"\n',
                        encoding="utf-8",
                    )
                    cfg = Config()
                    cfg.asr.provider = "openai"
                    cfg.refiner.provider = ref_prov

                    for deny_where in ("sibling", "path"):
                        blocked_node = (
                            cli_dir / "node.exe"
                            if deny_where == "sibling"
                            else path_node_dir / "node.exe"
                        )
                        blocked_abs = os.path.abspath(str(blocked_node))
                        case_env = {
                            **base_env,
                            bin_var: str(entry_path),
                            "PATH": "" if deny_where == "sibling" else str(path_node_dir),
                        }

                        def _stat_denying_node(
                            path: object,
                            *args: object,
                            _blocked_abs: str = blocked_abs,
                            _blocked_raw: str = str(blocked_node),
                            **kwargs: object,
                        ) -> os.stat_result:
                            if isinstance(path, (str, os.PathLike)):
                                if os.path.abspath(os.fspath(path)) == _blocked_abs:
                                    raise PermissionError(
                                        errno.EACCES, "Permission denied", _blocked_raw
                                    )
                            return real_os_stat(path, *args, **kwargs)  # type: ignore[arg-type]

                        forbidden_needles = (
                            cli_secret_tag,
                            path_secret_tag,
                            str(blocked_node),
                            str(entry_path),
                            "/node.exe",
                            "\\node.exe",
                            synth_openai_key,
                        )
                        with self.subTest(
                            entry=entry_kind, refiner=ref_prov, deny_where=deny_where
                        ):
                            with ExitStack() as stack:
                                for cm in (
                                    _without_os_fchmod(),
                                    mock.patch.object(sys, "platform", "win32"),
                                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                                    mock.patch.object(_os_compat, "harden_private_acl"),
                                    mock.patch.object(platform_windows, "is_native_windows", return_value=True),
                                    mock.patch.object(platform_windows, "probe_windows_host", return_value=fake_host),
                                    mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=FileNotFoundError("no ffmpeg")),
                                    mock.patch.object(session_ctx.SessionTracker, "resolve_session", return_value=None),
                                    mock.patch.object(control_ipc, "probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                                    mock.patch("os.stat", side_effect=_stat_denying_node),
                                ):
                                    stack.enter_context(cm)
                                mock_popen = stack.enter_context(
                                    mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn subprocess"))
                                )
                                mock_run = stack.enter_context(
                                    mock.patch("subprocess.run", side_effect=AssertionError("must not run subprocess"))
                                )
                                resolved, err = local_cli.inspect_explicit_local_cli_bin(
                                    entry_path, env=case_env
                                )
                                self.assertIsNone(resolved)
                                self.assertIsNotNone(err)
                                assert err is not None
                                self.assertIn("unable to verify Windows node.exe", err)
                                self.assertIn("Permission denied", err)
                                for needle in forbidden_needles:
                                    self.assertNotIn(needle, err)

                                with self.assertRaises(config_mod.ConfigError) as cm:
                                    config_mod.validate_local_cli_refiner_config(cfg, env=case_env)
                                cfg_err = str(cm.exception)
                                self.assertIn(bin_var, cfg_err)
                                self.assertIn("unable to verify Windows node.exe", cfg_err)
                                for needle in forbidden_needles:
                                    self.assertNotIn(needle, cfg_err)

                                out_buf = io.StringIO()
                                err_buf = io.StringIO()
                                with (
                                    mock.patch.dict(os.environ, case_env, clear=True),
                                    mock.patch("sys.stdout", out_buf),
                                    mock.patch("sys.stderr", err_buf),
                                ):
                                    rc_start = cli.main(["start", "--config", str(cfg_file)])
                                self.assertEqual(rc_start, 2)
                                start_out = out_buf.getvalue() + "\n" + err_buf.getvalue()
                                self.assertIn(bin_var, start_out)
                                self.assertIn("unable to verify Windows node.exe", start_out)
                                for needle in forbidden_needles:
                                    self.assertNotIn(needle, start_out)

                                doc_buf = io.StringIO()
                                with (
                                    mock.patch("shutil.which", return_value=None),
                                    mock.patch("sys.stdout", doc_buf),
                                ):
                                    rc_doc = cli_doctor._cmd_doctor(
                                        cfg, case_env, ping=False, as_json=True
                                    )
                                self.assertEqual(rc_doc, 1)
                                doc_raw = doc_buf.getvalue()
                                doc_rep = json.loads(doc_raw)
                                self.assertFalse(doc_rep["ok"])
                                self.assertIn(bin_var, doc_raw)
                                self.assertIn("unable to verify Windows node.exe", doc_raw)
                                for needle in forbidden_needles:
                                    self.assertNotIn(needle, doc_raw)

                                self.assertEqual(mock_popen.call_count, 0)
                                self.assertEqual(mock_run.call_count, 0)

    def test_windows_oneshot_commands_pass_cache_dir_and_no_double_hotkey_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-win-cachedir-") as td:
            cache_dir = Path(td) / "shim-cache"
            env = {"AGENT_VOICE_INPUT_WIN_CACHE_DIR": str(cache_dir)}
            cfg = Config()
            seen_cmds: list[list[str]] = []

            def _fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(list(cmd))
                payload = json.dumps(
                    {
                        "ok": True,
                        "ps_version": "5.1.19041",
                        "wave_in_devs": 1,
                        "hwnd": 42,
                        "process": "WindowsTerminal",
                        "title": "PowerShell",
                    }
                )
                return subprocess.CompletedProcess(cmd, 0, payload + "\n", "")

            with (
                mock.patch.object(platform_windows, "resolve_windows_powershell_exe", return_value=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"),
                mock.patch.object(platform_windows, "detect_windows_bridge_hotkey_conflicts", return_value=[]),
                mock.patch.object(platform_windows.subprocess, "run", side_effect=_fake_run),
            ):
                info = platform_windows.probe_windows_host(cfg, env=env)
                self.assertTrue(info["powershell_ok"])
                self.assertIn("-CacheDir", seen_cmds[-1])
                self.assertEqual(seen_cmds[-1][seen_cmds[-1].index("-CacheDir") + 1], str(cache_dir))

                win_plat = platform_windows.WindowsPlatform(cfg, env=env)
                with mock.patch.object(win_plat, "_standalone_subprocess_run", return_value=_fake_run):
                    fg = win_plat._probe_standalone_without_shim(probe_deadline=time.monotonic() + 5.0)
                self.assertEqual(fg.process, "WindowsTerminal")
                self.assertIn("-CacheDir", seen_cmds[-1])
                self.assertEqual(seen_cmds[-1][seen_cmds[-1].index("-CacheDir") + 1], str(cache_dir))

                # Standalone probe persists ui_culture so ui.language="auto" resolves zh/en in once/retry without shim
                from agent_voice_input.config import UiConfig
                from agent_voice_input.daemon_pipeline import _resolve_effective_ui_language

                for ui_cult, exp_lang in (("zh-CN", "zh"), ("en-US", "en")):
                    cult_plat = platform_windows.WindowsPlatform(cfg, env=env)

                    def _fake_cult_run(cmd, *_a, _c=ui_cult, **_kw):
                        pl = json.dumps(
                            {
                                "ok": True,
                                "hwnd": 77,
                                "process": "WindowsTerminal",
                                "title": "PowerShell",
                                "ui_culture": _c,
                            }
                        )
                        return subprocess.CompletedProcess(cmd, 0, pl + "\n", "")

                    with mock.patch.object(cult_plat, "_standalone_subprocess_run", return_value=_fake_cult_run):
                        fg_c = cult_plat.probe_standalone_foreground_window(timeout_sec=5.0)
                    self.assertEqual(fg_c.process, "WindowsTerminal")
                    self.assertEqual(cult_plat._host_ui_culture(), ui_cult)
                    self.assertEqual(
                        _resolve_effective_ui_language(
                            Config(ui=UiConfig(language="auto")),
                            env={},
                            platform=cult_plat,
                        ),
                        exp_lang,
                    )

            kt_cmds: list[list[str]] = []
            with (
                mock.patch.object(platform_windows, "resolve_windows_powershell_exe", return_value=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"),
                mock.patch.object(platform_windows, "stream_key_test_proc", side_effect=lambda cmd, **_kw: kt_cmds.append(list(cmd)) or 0),
                mock.patch.object(
                    platform_win_shim,
                    "validate_hotkey_for_platform",
                    wraps=platform_win_shim.validate_hotkey_for_platform,
                ) as mock_val,
            ):
                rc = platform_windows.run_windows_key_test(cfg, seconds=5, env=env)
            self.assertEqual(rc, 0)
            self.assertEqual(mock_val.call_count, 1)
            self.assertIn("-CacheDir", kt_cmds[0])
            self.assertEqual(kt_cmds[0][kt_cmds[0].index("-CacheDir") + 1], str(cache_dir))

    @unittest.skipIf(os.name == "nt", "POSIX-only fchmod deduplication check")
    def test_append_transcript_record_posix_uses_fchmod_without_pre_open_chmod(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-n1-posix-") as td:
            tdir = Path(td) / "transcripts"
            rec = {
                "id": "20261218-100000-abcd",
                "ts": "2026-12-18T10:00:00+08:00",
                "asr_text": "hello",
                "final_text": "hello",
            }
            p1 = audio_proc.append_transcript_record(tdir, rec)
            self.assertIsNotNone(p1)
            with (
                mock.patch.object(_os_compat, "chmod_private", wraps=_os_compat.chmod_private) as mock_chmod,
                mock.patch.object(_os_compat, "fchmod_private", wraps=_os_compat.fchmod_private) as mock_fchmod,
            ):
                p2 = audio_proc.append_transcript_record(tdir, rec)
            self.assertEqual(p2, p1)
            mock_chmod.assert_not_called()
            mock_fchmod.assert_called_once()

    def test_windows_platform_startup_stats_and_reopen_count_parsing(self) -> None:
        from agent_voice_input.platform_common import MicrophoneUnavailableError
        from agent_voice_input.platform_win_shim import WinShimPlatformBase

        self.assertEqual(WinShimPlatformBase._parse_startup_reopen_count(None), 0)
        self.assertEqual(WinShimPlatformBase._parse_startup_reopen_count(0), 0)
        self.assertEqual(WinShimPlatformBase._parse_startup_reopen_count(-2), 0)
        self.assertEqual(WinShimPlatformBase._parse_startup_reopen_count(True), 0)
        self.assertEqual(WinShimPlatformBase._parse_startup_reopen_count("bad"), 0)
        self.assertEqual(WinShimPlatformBase._parse_startup_reopen_count(1), 1)
        self.assertEqual(WinShimPlatformBase._parse_startup_reopen_count(99), 3)

        with tempfile.TemporaryDirectory(prefix="avi-win-reopen-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            plat = platform_windows.WindowsPlatform(Config(), env={"HOME": td})
            plat._ensure_shim = lambda **_kw: True  # type: ignore[method-assign]
            plat._current_shim_writer = lambda: object()  # type: ignore[method-assign]
            try:
                plat._shim_rpc = lambda _req, **_kw: {  # type: ignore[method-assign]
                    "ok": True,
                    "rec_error": "",
                    "startup_reopen_count": 1,
                }
                plat.start_recording(rt, seq_id=1)
                self.assertEqual(plat.startup_stats(), {"reopen_count": 1})

                plat._shim_rpc = lambda _req, **_kw: {  # type: ignore[method-assign]
                    "ok": False,
                    "rec_error": "mic_busy:wasapi_startup_no_frames",
                    "startup_reopen_count": 1,
                }
                with self.assertRaises(MicrophoneUnavailableError) as cm:
                    plat.start_recording(rt, seq_id=2)
                self.assertEqual(cm.exception.reason_code, "mic_no_stream")
                self.assertEqual(getattr(cm.exception, "startup_reopen_count", 0), 1)
            finally:
                plat.close()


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
