"""Cross-platform offline unit tests for native Windows M2-B terminal routing, hooks, and PowerShell integration.

Mock-based test classes run with zero skips on both POSIX and Windows (using synthetic stat/API
mocks instead of OS symlinks so native Windows CI runs without Developer Mode privileges).
``TestNativeWindowsRealTerminalHooksAndWin32`` executes real PowerShell/Win32 checks on native
Windows only and is skipped on POSIX.
"""
from __future__ import annotations

import ast
import ctypes
import errno
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import venv

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input import cli_common  # noqa: E402
from agent_voice_input import cli_doctor  # noqa: E402
from agent_voice_input import cli_setup  # noqa: E402
from agent_voice_input import integrate as integrate_mod  # noqa: E402
from agent_voice_input import remote_foreground  # noqa: E402
from agent_voice_input import session_ctx  # noqa: E402
from agent_voice_input import session_discovery  # noqa: E402
from agent_voice_input import session_registry  # noqa: E402
from agent_voice_input import session_title  # noqa: E402
from agent_voice_input._vendor.py_zerokit import file_lock as _zerokit_file_lock  # noqa: E402
from agent_voice_input.config import ConfigError  # noqa: E402
from agent_voice_input.platform_win_shim import (  # noqa: E402
    normalize_explicit_windows_shell_title,
)
from agent_voice_input.session_model import (  # noqa: E402
    TitleHint,
    parse_window_title_hint,
)


_REAL_WIN32_CREATE_PRIVATE_FILE_FD = _os_compat._win32_create_private_file_fd


def _mock_win32_create_private_file_fd(
    recorded: list[Path] | None = None,
):
    def _impl(path: str | os.PathLike[str]) -> int:
        p = Path(os.fspath(path))
        if recorded is not None:
            recorded.append(p)
        if os.name == "nt":
            return _REAL_WIN32_CREATE_PRIVATE_FILE_FD(p)
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        return os.open(str(p), flags, 0o600)

    return _impl


def _make_win_env(home: Path, local_appdata: Path | None = None) -> dict[str, str]:
    env = {"USERPROFILE": str(home)}
    if local_appdata is not None:
        env["LOCALAPPDATA"] = str(local_appdata)
    return env


def _write_claude_jsonl(path: Path, sid: str, cwd: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "type": "user",
        "sessionId": sid,
        "cwd": cwd,
        "isSidechain": False,
        "message": {"role": "user", "content": "hello"},
    }
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")


def _write_codex_rollout(path: Path, sid: str, cwd: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "type": "session_meta",
        "payload": {"id": sid, "cwd": cwd, "source": "cli"},
    }
    turn = {
        "type": "response_item",
        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    }
    path.write_text(json.dumps(meta) + "\n" + json.dumps(turn) + "\n", encoding="utf-8")


def _write_agy_transcript(home: Path, cid: str, cwd: str) -> Path:
    tp = (
        home
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / cid
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )
    tp.parent.mkdir(parents=True, exist_ok=True)
    rec = {"role": "user", "content": "working in repo", "cwd": cwd}
    tp.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    return tp


class TestOsCompatWindowsM2BPrimitives(unittest.TestCase):
    """Tests for Layer-4 CONOUT$ OSC 2, bounded ancestor traversal, AGY lock verification, and platform tags."""

    def test_host_platform_tag_and_posix_host_flag(self) -> None:
        with mock.patch.object(_os_compat, "is_windows", return_value=True):
            self.assertEqual(_os_compat.host_platform_tag({}), "windows")
            self.assertFalse(_os_compat.is_wsl_or_posix_host())
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=False),
            mock.patch.object(_os_compat.sys, "platform", "darwin"),
        ):
            self.assertEqual(_os_compat.host_platform_tag({}), "darwin")
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=False),
            mock.patch.object(_os_compat.sys, "platform", "linux"),
        ):
            self.assertEqual(_os_compat.host_platform_tag({"WSL_DISTRO_NAME": "Ubuntu"}), "wsl")
            self.assertEqual(_os_compat.host_platform_tag({}), "linux")

    def test_write_windows_console_osc2_conout_only_and_guards(self) -> None:
        written_calls: list[tuple[str, int]] = []
        closed: list[int] = []

        def _make_api(
            *,
            handle: int = 77,
            mode_ok: int = 1,
            mode_val: int = 0x0004,
            write_ok: int = 1,
            short_write: bool = False,
        ):
            def _get_mode(_h: int, out_ptr: object) -> int:
                ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = mode_val
                return mode_ok

            def _write_console(h: int, text: str, length: int, out_ptr: object, _res: object) -> int:
                self.assertEqual(h, handle)
                written_calls.append((text, length))
                ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = (
                    max(0, length - 1) if short_write else length
                )
                return write_ok

            return _os_compat._Win32ConsoleApi(
                create_file=lambda *args: handle,
                get_console_mode=_get_mode,
                write_console=_write_console,
                close_handle=lambda h: closed.append(h) or 1,
                c_uint32=ctypes.c_uint32,
                byref=ctypes.byref,
                invalid_handle_value=-1,
            )

        with mock.patch.object(_os_compat, "is_windows", return_value=False):
            self.assertFalse(_os_compat.write_windows_console_osc2("claude · app [#12345678]"))

        stdout_buf = io.StringIO()
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat, "_load_win32_console_api", return_value=_make_api()),
            mock.patch.object(sys, "stdout", stdout_buf),
        ):
            # Filters C0 + DEL + C1 (\x9d OSC / \x9c ST) and passes UTF-16 code-unit length for non-BMP emoji
            ok = _os_compat.write_windows_console_osc2("agy · \U0001f680app\x1b\n\x9d\x9c [#12345678]")
        self.assertTrue(ok)
        self.assertEqual(stdout_buf.getvalue(), "")
        expected_payload = "\x1b]2;agy · \U0001f680app [#12345678]\x07"
        expected_utf16_units = len(expected_payload.encode("utf-16-le")) // 2
        self.assertEqual(expected_utf16_units, len(expected_payload) + 1)
        self.assertEqual(written_calls, [(expected_payload, expected_utf16_units)])
        self.assertEqual(closed, [77])

        # VT mode disabled (0x0000) must return False without calling WriteConsoleW
        written_calls.clear()
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat, "_load_win32_console_api", return_value=_make_api(mode_val=0)),
        ):
            self.assertFalse(_os_compat.write_windows_console_osc2("title"))
        self.assertEqual(written_calls, [])

        # Invalid handle, non-console handle, short write, and empty/C1-only title all fail safely
        with mock.patch.object(_os_compat, "is_windows", return_value=True):
            self.assertFalse(_os_compat.write_windows_console_osc2("\x00\x07\x9d\x9c"))
            with mock.patch.object(_os_compat, "_load_win32_console_api", return_value=_make_api(handle=-1)):
                self.assertFalse(_os_compat.write_windows_console_osc2("title"))
            with mock.patch.object(_os_compat, "_load_win32_console_api", return_value=_make_api(mode_ok=0)):
                self.assertFalse(_os_compat.write_windows_console_osc2("title"))
            with mock.patch.object(_os_compat, "_load_win32_console_api", return_value=_make_api(short_write=True)):
                self.assertFalse(_os_compat.write_windows_console_osc2("title"))

    def test_find_windows_ancestor_cli_pid_bounded_parent_walk(self) -> None:
        # Process tree: 100 (wt.exe) -> 200 (pwsh.exe) -> 300 (claude.exe) -> 400 (powershell.exe) -> 500 (python.exe)
        # Unrelated sibling: 999 (claude.exe) under 100 must NEVER be returned!
        fake_table = {
            500: (400, "python.exe"),
            400: (300, "powershell.exe"),
            300: (200, "claude.exe"),
            200: (100, "pwsh.exe"),
            100: (1, "WindowsTerminal.exe"),
            999: (100, "claude.exe"),
        }
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=fake_table),
        ):
            self.assertEqual(
                _os_compat.find_windows_ancestor_cli_pid(("claude",), start_pid=500),
                300,
            )
            self.assertEqual(
                _os_compat.find_windows_ancestor_cli_pid(("agy", "antigravity"), start_pid=500),
                0,
            )
            chain = _os_compat.iter_windows_ancestor_chain(start_pid=500, max_hops=3)
            self.assertEqual(chain, [(500, "python.exe"), (400, "powershell.exe"), (300, "claude.exe")])

        # Cycle protection
        cyclic = {10: (20, "a.exe"), 20: (10, "b.exe")}
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=cyclic),
        ):
            self.assertEqual(_os_compat.find_windows_ancestor_cli_pid(("claude",), start_pid=10), 0)

    def test_verify_windows_agy_presence_lock_fail_closed_matrix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-agylock-") as td:
            lock_f = Path(td) / "aaaa1111-2222-3333-4444-555566667777.lock"
            lock_f.write_text("", encoding="utf-8")

            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                # Missing owner_pid or owner_created_at -> owner_unverified (fail-closed)
                self.assertEqual(
                    _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=0, owner_created_at=100),
                    "owner_unverified",
                )
                self.assertEqual(
                    _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=4242, owner_created_at=0),
                    "owner_unverified",
                )
                # UNC path -> invalid
                self.assertEqual(
                    _os_compat.verify_windows_agy_presence_lock(r"\\server\share\a.lock", owner_pid=100, owner_created_at=1),
                    "invalid",
                )
                # Missing lock file -> lock_released
                self.assertEqual(
                    _os_compat.verify_windows_agy_presence_lock(Path(td) / "missing.lock", owner_pid=100, owner_created_at=1),
                    "lock_released",
                )
                # Dead PID -> lock_released
                with mock.patch.object(_os_compat, "probe_pid_liveness", return_value="gone"):
                    self.assertEqual(
                        _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=4242, owner_created_at=100),
                        "lock_released",
                    )
                # Creation time lookup failure -> owner_unverified (fail-closed)
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=0),
                ):
                    self.assertEqual(
                        _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=4242, owner_created_at=100),
                        "owner_unverified",
                    )
                # Snapshot failure -> owner_unverified (MUST fail closed, never valid!)
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=100),
                    mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value={}),
                ):
                    self.assertEqual(
                        _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=4242, owner_created_at=100),
                        "owner_unverified",
                    )
                # PID recycled to unrelated executable -> lock_released
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=100),
                    mock.patch.object(
                        _os_compat,
                        "_snapshot_windows_process_parents",
                        return_value={4242: (1, "notepad.exe")},
                    ),
                ):
                    self.assertEqual(
                        _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=4242, owner_created_at=100),
                        "lock_released",
                    )
                # Unlocked empty file with alive agy.exe -> lock_released (P1-1: real lock required!)
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=100),
                    mock.patch.object(
                        _os_compat,
                        "_snapshot_windows_process_parents",
                        return_value={4242: (1, "agy.exe")},
                    ),
                ):
                    self.assertEqual(
                        _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=4242, owner_created_at=100),
                        "lock_released",
                    )
                # Real held exclusive lock + alive agy.exe + matching creation time -> valid;
                # mismatched creation time (recycled PID) -> lock_released; after release -> lock_released!
                held_lock = _zerokit_file_lock.acquire(lock_f, blocking=False, shared=False)
                try:
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                        mock.patch.object(
                            _os_compat,
                            "_snapshot_windows_process_parents",
                            return_value={4242: (1, "agy.exe")},
                        ),
                        mock.patch.object(
                            _os_compat, "get_windows_process_creation_time", return_value=133700000000000000
                        ),
                    ):
                        self.assertEqual(
                            _os_compat.verify_windows_agy_presence_lock(
                                lock_f, owner_pid=4242, owner_created_at=133700000000000000
                            ),
                            "valid",
                        )
                        self.assertEqual(
                            _os_compat.verify_windows_agy_presence_lock(
                                lock_f, owner_pid=4242, owner_created_at=133600000000000000
                            ),
                            "lock_released",
                        )
                finally:
                    held_lock.release()
                # After lock released (e.g. switched CID), even alive agy.exe returns lock_released
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=100),
                    mock.patch.object(
                        _os_compat,
                        "_snapshot_windows_process_parents",
                        return_value={4242: (1, "agy.exe")},
                    ),
                ):
                    self.assertEqual(
                        _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=4242, owner_created_at=100),
                        "lock_released",
                    )
                # Reparse point lock file -> invalid
                fake_junc = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_reparse_tag=0xA000000C)
                with mock.patch.object(_os_compat.os, "lstat", return_value=fake_junc):
                    self.assertEqual(
                        _os_compat.verify_windows_agy_presence_lock(lock_f, owner_pid=4242, owner_created_at=100),
                        "invalid",
                    )

                # P1-A: Native Win32 _probe_windows_file_lock_held probes full 64-bit range [0, 2^64-1],
                # maps ERROR_LOCK_VIOLATION (33) -> 'held', ERROR_SHARING_VIOLATION (32) -> 'error' (NOT 'held')!
                class _FakeOv:
                    Offset: int = 0
                    OffsetHigh: int = 0

                last_err_box = [0]
                lock_calls: list[tuple[int, int, int, int, int, int]] = []
                unlock_calls: list[tuple[int, int, int, int, int]] = []

                def _make_lock_api(*, create_ret: int, create_err: int, lock_ret: int, lock_err: int):
                    def _create(*args: object) -> int:
                        # Verify FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE and OPEN_EXISTING
                        self.assertEqual(args[2], 0x07)
                        self.assertEqual(args[4], 3)
                        last_err_box[0] = create_err
                        return create_ret

                    def _lock(h: int, flags: int, res: int, low: int, high: int, ov: _FakeOv) -> int:
                        lock_calls.append((h, flags, low, high, ov.Offset, ov.OffsetHigh))
                        last_err_box[0] = lock_err
                        return lock_ret

                    def _unlock(h: int, res: int, low: int, high: int, ov: _FakeOv) -> int:
                        unlock_calls.append((h, low, high, ov.Offset, ov.OffsetHigh))
                        return 1

                    return _os_compat._Win32LockProbeApi(
                        create_file=_create,
                        lock_file_ex=_lock,
                        unlock_file_ex=_unlock,
                        close_handle=lambda _h: 1,
                        overlapped_cls=_FakeOv,
                        byref=lambda obj: obj,
                        get_last_error=lambda: last_err_box[0],
                        set_last_error=lambda v: last_err_box.__setitem__(0, int(v)),
                        invalid_handle_value=-1,
                    )

                with mock.patch.object(_os_compat.os, "name", "nt"):
                    # ERROR_SHARING_VIOLATION (32) must NEVER be treated as 'held'
                    with mock.patch.object(
                        _os_compat,
                        "_load_win32_lock_probe_api",
                        return_value=_make_lock_api(create_ret=-1, create_err=32, lock_ret=0, lock_err=0),
                    ):
                        self.assertEqual(_os_compat._probe_windows_file_lock_held(lock_f), "error")
                    # ERROR_LOCK_VIOLATION (33) on full 64-bit range -> 'held'
                    lock_calls.clear()
                    with mock.patch.object(
                        _os_compat,
                        "_load_win32_lock_probe_api",
                        return_value=_make_lock_api(create_ret=88, create_err=0, lock_ret=0, lock_err=33),
                    ):
                        self.assertEqual(_os_compat._probe_windows_file_lock_held(lock_f), "held")
                    self.assertEqual(lock_calls, [(88, 0x03, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0)])
                    # LockFileEx succeeds -> unlocks exact full 64-bit range and returns 'unlocked'
                    lock_calls.clear()
                    unlock_calls.clear()
                    with mock.patch.object(
                        _os_compat,
                        "_load_win32_lock_probe_api",
                        return_value=_make_lock_api(create_ret=99, create_err=0, lock_ret=1, lock_err=0),
                    ):
                        self.assertEqual(_os_compat._probe_windows_file_lock_held(lock_f), "unlocked")
                    self.assertEqual(lock_calls, [(99, 0x03, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0)])
                    self.assertEqual(unlock_calls, [(99, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0)])

    def test_windows_documents_dir_known_folder_onedrive_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-docs-") as td:
            root = Path(td)
            home = root / "home"
            od = root / "OneDrive"
            known = root / "CustomDocs"
            (od / "Documents" / "PowerShell").mkdir(parents=True)
            known.mkdir(parents=True)
            home.mkdir()
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                # Known Folder takes precedence for BOTH env=None AND dict(os.environ) copy (P1-C)
                with mock.patch.object(
                    _os_compat, "_query_windows_known_documents_dir", return_value=str(known)
                ):
                    self.assertEqual(
                        _os_compat.windows_documents_dir(home, None, home_explicit=False),
                        known,
                    )
                    self.assertEqual(
                        _os_compat.windows_documents_dir(home, dict(os.environ), home_explicit=False),
                        known,
                    )
                    # Explicit home or sandbox-overridden env stays isolated from host Known Folder
                    self.assertEqual(
                        _os_compat.windows_documents_dir(home, None, home_explicit=True),
                        home / "Documents",
                    )
                    self.assertEqual(
                        _os_compat.windows_documents_dir(
                            home, {"USERPROFILE": str(home), "OneDrive": str(od)}, home_explicit=False
                        ),
                        od / "Documents",
                    )
                    self.assertEqual(
                        _os_compat.windows_documents_dir(home, {}, home_explicit=False),
                        home / "Documents",
                    )
                # UNC Known Folder rejected safely
                with mock.patch.object(
                    _os_compat, "_query_windows_known_documents_dir", return_value=r"\\srv\share\Docs"
                ):
                    self.assertEqual(
                        _os_compat.windows_documents_dir(home, None, home_explicit=False),
                        home / "Documents",
                    )
                # UNC OneDrive ignored
                self.assertEqual(
                    _os_compat.windows_documents_dir(home, {"OneDrive": r"\\srv\share"}, home_explicit=True),
                    home / "Documents",
                )


class TestWindowsSessionRegistryAndTitle(unittest.TestCase):
    """Tests for session_registry, session_discovery, and session_title under mocked native Windows."""

    def test_registry_write_read_prune_unc_and_reparse_guards_on_windows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-reg-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            home.mkdir()
            cl_sid = "11112222-3333-4444-5555-666677778888"
            cl_tp = home / ".claude" / "projects" / "c-repos-app" / f"{cl_sid}.jsonl"
            _write_claude_jsonl(cl_tp, cl_sid, r"C:\repos\MyApp")

            win32_created_paths: list[Path] = []
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl") as m_harden,
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(win32_created_paths),
                ),
            ):
                # P1-7: UNC runtime_dir refused BEFORE calling ensure_secure_dir
                with (
                    mock.patch.object(
                        session_registry,
                        "ensure_secure_dir",
                        side_effect=AssertionError("must reject UNC runtime_dir before ensure_secure_dir"),
                    ),
                    self.assertRaises(ValueError),
                ):
                    session_registry.write_session_registry_entry(
                        r"\\evil\share\runtime",
                        cli="claude",
                        session_id=cl_sid,
                        jsonl_path=str(cl_tp),
                        cwd=r"C:\repos\MyApp",
                        agent_pid=5001,
                    )

                # UNC jsonl_path refused on write
                with self.assertRaises(ValueError):
                    session_registry.write_session_registry_entry(
                        rt,
                        cli="claude",
                        session_id=cl_sid,
                        jsonl_path=r"\\evil\share\s.jsonl",
                        cwd=r"C:\repos\MyApp",
                        agent_pid=5001,
                    )

                # P0-1: Native Windows refuses agent_pid=0 for claude & agy
                with self.assertRaises(ValueError):
                    session_registry.write_session_registry_entry(
                        rt,
                        cli="claude",
                        session_id=cl_sid,
                        jsonl_path=str(cl_tp),
                        cwd=r"C:\repos\MyApp",
                        agent_pid=0,
                    )

                with mock.patch.object(
                    _os_compat, "get_windows_process_creation_time", return_value=999000111
                ):
                    reg_file = session_registry.write_session_registry_entry(
                        rt,
                        cli="claude",
                        session_id=cl_sid,
                        jsonl_path=str(cl_tp),
                        cwd=r"c:\repos\MyApp",
                        agent_pid=5001,
                    )
                self.assertTrue(reg_file.is_file())
                # P2-1: Assert the registry payload temp file itself was created via Windows
                # creation-time private DACL helper (cannot be satisfied by .prune.stamp).
                reg_tmp_calls = [
                    p
                    for p in win32_created_paths
                    if p.parent == reg_file.parent
                    and p.name.startswith(f".{reg_file.name}.")
                    and p.name.endswith(".tmp")
                ]
                self.assertEqual(len(reg_tmp_calls), 1)
                self.assertTrue(
                    any(
                        c.args[0] == reg_file.parent and c.kwargs.get("is_dir") is True
                        for c in m_harden.call_args_list
                    )
                )
                rec = session_registry._read_trusted_local_registry_json(reg_file)
                self.assertIsNotNone(rec)
                assert rec is not None
                self.assertEqual(rec["cwd"], "C:/repos/MyApp")
                self.assertEqual(rec["agent_pid"], 5001)
                self.assertEqual(rec["pid_created_at"], 999000111)

                # Lookup succeeds when agent_pid is alive with matching exe & creation time
                hint = TitleHint(session_token="11112222", is_full_uuid=False, cli="claude", explicit_cli=True)
                nonproc = root / "no-proc"
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(
                        _os_compat, "_snapshot_windows_process_parents", return_value={5001: (1, "claude.exe")}
                    ),
                    mock.patch.object(
                        _os_compat, "get_windows_process_creation_time", return_value=999000111
                    ),
                ):
                    hit, verdict = session_registry._lookup_in_registry_detailed(
                        hint, [rt], home, nonproc
                    )
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit.match.session_id, cl_sid)
                self.assertEqual(hit.agent_pid, 5001)
                self.assertFalse(verdict.stale_exited)

                # P0-1: perm liveness, PID recycled (different creation time), or wrong exe -> stale_exited
                for liveness, table, ctime in (
                    ("perm", {5001: (1, "claude.exe")}, 999000111),
                    ("alive", {5001: (1, "claude.exe")}, 888000222),
                    ("alive", {5001: (1, "notepad.exe")}, 999000111),
                    ("gone", {}, 0),
                ):
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value=liveness),
                        mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=table),
                        mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=ctime),
                    ):
                        bad_hit, bad_verdict = session_registry._lookup_in_registry_detailed(
                            hint, [rt], home, nonproc
                        )
                    self.assertIsNone(bad_hit)
                    self.assertTrue(bad_verdict.stale_exited)

                # P0-1: Hand-crafted registry JSON with no PID (agent_pid=0) MUST fail closed on Windows
                no_pid_file = rt / "sessions" / "claude-22223333.json"
                no_pid_file.write_text(
                    json.dumps(
                        {
                            "cli": "claude",
                            "session_id": "22223333-4444-5555-6666-777788889999",
                            "jsonl_path": str(cl_tp),
                            "cwd": "C:/repos/MyApp",
                            "updated_at": 1_000_000.0,
                        }
                    ),
                    encoding="utf-8",
                )
                no_pid_hint = TitleHint(
                    session_token="22223333", is_full_uuid=False, cli="claude", explicit_cli=True
                )
                np_hit, np_verdict = session_registry._lookup_in_registry_detailed(
                    no_pid_hint, [rt], home, nonproc
                )
                self.assertIsNone(np_hit)
                self.assertTrue(np_verdict.stale_exited)
                no_pid_file.unlink()

                # P1-4: Prune uses os.lstat (never DirEntry.stat's Windows (0, 0)) & avoids ps
                stale_tmp = rt / "sessions" / ".claude-dead.1.tmp"
                stale_tmp.write_text("x", encoding="utf-8")
                old_ts = 1_000_000.0
                os.utime(reg_file, (old_ts, old_ts))
                os.utime(stale_tmp, (old_ts, old_ts))
                orig_scandir = os.scandir

                class _FakeWinZeroInoEntry:
                    def __init__(self, inner: os.DirEntry[str]) -> None:
                        self._inner = inner
                        self.name = inner.name
                        self.path = inner.path

                    def stat(self, *, follow_symlinks: bool = True) -> object:
                        real_st = self._inner.stat(follow_symlinks=follow_symlinks)
                        return SimpleNamespace(
                            st_mode=real_st.st_mode,
                            st_dev=0,
                            st_ino=0,
                            st_mtime=real_st.st_mtime,
                            st_uid=getattr(real_st, "st_uid", 0),
                        )

                class _FakeWinScandir:
                    def __init__(self, inner: object) -> None:
                        self._inner = inner

                    def __enter__(self) -> "_FakeWinScandir":
                        self._inner.__enter__()  # type: ignore[attr-defined]
                        return self

                    def __exit__(self, *args: object) -> None:
                        self._inner.__exit__(*args)  # type: ignore[attr-defined]

                    def __iter__(self):
                        for e in self._inner:  # type: ignore[attr-defined]
                            yield _FakeWinZeroInoEntry(e)

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="gone"),
                    mock.patch.object(
                        session_registry.os,
                        "scandir",
                        side_effect=lambda p: _FakeWinScandir(orig_scandir(p)),
                    ),
                    mock.patch.object(
                        session_registry, "ps_proc_info", side_effect=AssertionError("must not invoke ps")
                    ),
                ):
                    removed = session_registry.prune_stale_session_registry(
                        rt, now_ts=old_ts + 8 * 86400.0, proc_root=nonproc
                    )
                self.assertEqual(removed, 2)
                self.assertFalse(reg_file.exists())
                self.assertFalse(stale_tmp.exists())

    def test_prune_stale_session_registry_stops_when_budget_exhausted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-prune-budget-") as td:
            rt = Path(td) / "rt"
            old_ts = 1_700_000_000.0
            created: list[Path] = []
            for idx in range(5):
                p = session_registry.write_session_registry_entry(
                    rt,
                    cli="codex",
                    session_id=f"{(0x30000000 + idx):08x}-aaaa-bbbb-cccc-ddddeeeeffff",
                    jsonl_path="/tmp/stale.jsonl",
                    cwd="/tmp/repo",
                    agent_pid=999900 + idx,
                    **({"pid_created_at": 1234567890} if os.name == "nt" else {}),
                )
                os.utime(p, (old_ts, old_ts))
                created.append(p)

            clock = [100.0]
            reads = [0]

            def _slow_read(_path: Path) -> tuple[str, None]:
                reads[0] += 1
                clock[0] += 0.30
                return "corrupt", None

            nonproc = Path(td) / "nonproc"
            with (
                mock.patch.object(session_registry.time, "monotonic", side_effect=lambda: clock[0]),
                mock.patch.object(
                    session_registry, "_read_trusted_local_registry_json_with_status", side_effect=_slow_read
                ),
            ):
                removed = session_registry.prune_stale_session_registry(
                    rt,
                    now_ts=old_ts + 8 * 86400.0,
                    proc_root=nonproc,
                    prune_budget_sec=0.5,
                )

            self.assertEqual(reads[0], 2)
            self.assertEqual(removed, 2)
            remaining = [p for p in created if p.exists()]
            self.assertEqual(len(remaining), 3)

    def test_prune_stale_session_registry_skips_transient_unreadable_but_prunes_corrupt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-prune-unreadable-") as td:
            rt = Path(td) / "rt"
            old_ts = 1_700_000_000.0

            p_perm = session_registry.write_session_registry_entry(
                rt,
                cli="codex",
                session_id="40000001-aaaa-bbbb-cccc-ddddeeeeffff",
                jsonl_path="/tmp/live1.jsonl",
                cwd="/tmp/repo",
                agent_pid=os.getpid(),
                **({"pid_created_at": 1234567890} if os.name == "nt" else {}),
            )
            os.utime(p_perm, (old_ts, old_ts))

            p_read_err = session_registry.write_session_registry_entry(
                rt,
                cli="claude",
                session_id="40000002-aaaa-bbbb-cccc-ddddeeeeffff",
                jsonl_path="/tmp/live2.jsonl",
                cwd="/tmp/repo",
                agent_pid=os.getpid(),
                **({"pid_created_at": 1234567890} if os.name == "nt" else {}),
            )
            os.utime(p_read_err, (old_ts, old_ts))

            sdir = rt / "sessions"
            p_corrupt = sdir / "agy-40000003.json"
            _os_compat.atomic_write_private_bytes(p_corrupt, b"{broken json", mode=0o600, dir_sync=False)
            os.utime(p_corrupt, (old_ts, old_ts))

            p_nondict = sdir / "agy-40000004.json"
            _os_compat.atomic_write_private_bytes(p_nondict, b"[1, 2, 3]\n", mode=0o600, dir_sync=False)
            os.utime(p_nondict, (old_ts, old_ts))

            p_oversize = sdir / "agy-40000005.json"
            _os_compat.atomic_write_private_bytes(p_oversize, b"x" * 262145, mode=0o600, dir_sync=False)
            os.utime(p_oversize, (old_ts, old_ts))

            orig_open = _os_compat.open_readonly_file
            orig_read = os.read
            read_err_fds: set[int] = set()

            def _flaky_open(path: Path | str, flags: int) -> int:
                if Path(path).name == p_perm.name:
                    raise PermissionError(errno.EACCES, "transient sharing conflict")
                fd = orig_open(path, flags)
                if Path(path).name == p_read_err.name:
                    read_err_fds.add(fd)
                return fd

            def _flaky_read(fd: int, n: int) -> bytes:
                if fd in read_err_fds:
                    read_err_fds.discard(fd)
                    raise OSError(errno.EIO, "transient read error")
                return orig_read(fd, n)

            nonproc = Path(td) / "nonproc"
            with (
                mock.patch.object(session_registry._os_compat, "open_readonly_file", side_effect=_flaky_open),
                mock.patch.object(session_registry.os, "read", side_effect=_flaky_read),
            ):
                removed = session_registry.prune_stale_session_registry(
                    rt,
                    now_ts=old_ts + 8 * 86400.0,
                    proc_root=nonproc,
                )

            self.assertEqual(removed, 3)
            self.assertTrue(p_perm.is_file(), "transient PermissionError must NOT delete live session registry")
            self.assertTrue(p_read_err.is_file(), "transient os.read error must NOT delete live session registry")
            self.assertFalse(p_corrupt.exists())
            self.assertFalse(p_nondict.exists())
            self.assertFalse(p_oversize.exists())

    def test_prune_tristate_linux_proc_transient_errors_vs_dead_and_strict_routing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-prune-proc-tristate-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            fake_proc = root / "proc"
            home.mkdir()
            fake_proc.mkdir()
            old_ts = 1_700_000_000.0
            now_ts = old_ts + 8 * 86400.0

            def _mk_proc(pid: int, comm: str, cmdline: bytes) -> Path:
                pdir = fake_proc / str(pid)
                pdir.mkdir()
                (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
                (pdir / "cmdline").write_bytes(cmdline)
                return pdir

            # Live matching claude PID
            _mk_proc(61001, "claude", b"claude\x00--resume\x0051000001-aaaa-bbbb-cccc-ddddeeeeffff\x00")
            # Transient PermissionError on stat(pdir)
            _mk_proc(61002, "claude", b"claude\x00")
            # Transient OSError(EIO) on reading comm/cmdline
            _mk_proc(61003, "codex", b"codex\x00")
            # Transient PermissionError on reading cmdline (comm succeeds)
            _mk_proc(61004, "node", b"node\x00/usr/bin/claude\x00")
            # Confirmed dead via ENOENT (PID 61005 does not exist in fake_proc)
            # Confirmed dead via ENOENT while reading cmdline (process vanished mid-probe)
            p_vanish = fake_proc / "61006"
            p_vanish.mkdir()
            (p_vanish / "comm").write_text("codex\n", encoding="utf-8")
            # Confirmed PID reuse: non-CLI cmdline (`bash`)
            _mk_proc(61007, "bash", b"-bash\x00")
            # Confirmed PID reuse: headless `claude -p`
            _mk_proc(61008, "claude", b"claude\x00-p\x00hello\x00")
            # Confirmed non-directory entry under /proc/<pid>
            (fake_proc / "61009").write_text("not-a-dir", encoding="utf-8")
            # Confirmed empty comm & cmdline
            _mk_proc(61010, "", b"")
            # Confirmed zombie (Z) retaining CLI comm with empty cmdline
            p_zombie_empty = _mk_proc(61011, "codex", b"")
            (p_zombie_empty / "stat").write_text("61011 (codex) Z 1 1 1 0 -1\n", encoding="utf-8")
            # Confirmed zombie (Z) retaining CLI comm & cmdline (stat reports Z)
            p_zombie_stat = _mk_proc(61012, "claude", b"claude\x00")
            (p_zombie_stat / "stat").write_text("61012 (claude) Z 1 1 1 0 -1\n", encoding="utf-8")
            # Confirmed dead (X) process via stat
            p_dead_x = _mk_proc(61013, "codex", b"codex\x00")
            (p_dead_x / "stat").write_text("61013 (codex) X 1 1 1 0 -1\n", encoding="utf-8")
            # Transient PermissionError reading /proc/<pid>/stat
            p_stat_err = _mk_proc(61014, "codex", b"codex\x00")
            (p_stat_err / "stat").write_text("61014 (codex) S 1 1 1 0 -1\n", encoding="utf-8")
            # Live process where comm="codex" succeeds but cmdline ALONE raises EACCES
            _mk_proc(61015, "codex", b"codex\x00app-server\x00")

            cl_sid_stat_err = "51000002-aaaa-bbbb-cccc-ddddeeeeffff"
            cl_tp_stat_err = home / ".claude" / "projects" / "repo" / f"{cl_sid_stat_err}.jsonl"
            _write_claude_jsonl(cl_tp_stat_err, cl_sid_stat_err, "/tmp/repo")
            cx_sid_cmd_only = "51000015-aaaa-bbbb-cccc-ddddeeeeffff"
            cx_tp_cmd_only = home / ".codex" / "sessions" / "2026" / f"rollout-2026-{cx_sid_cmd_only}.jsonl"
            cx_tp_cmd_only.parent.mkdir(parents=True, exist_ok=True)
            cx_tp_cmd_only.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": cx_sid_cmd_only, "source": "cli", "cwd": "/tmp/repo"}}) + "\n",
                encoding="utf-8",
            )
            cl_sid_zombie = "51000012-aaaa-bbbb-cccc-ddddeeeeffff"
            cl_tp_zombie = home / ".claude" / "projects" / "repo" / f"{cl_sid_zombie}.jsonl"
            _write_claude_jsonl(cl_tp_zombie, cl_sid_zombie, "/tmp/repo")

            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                entries: dict[str, Path] = {}
                specs = [
                    ("live", "claude", "51000001-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/1.jsonl", 61001),
                    ("stat_perm", "claude", cl_sid_stat_err, str(cl_tp_stat_err), 61002),
                    ("comm_eio", "codex", "51000003-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/3.jsonl", 61003),
                    ("cmd_perm", "claude", "51000004-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/4.jsonl", 61004),
                    ("enoent_dir", "codex", "51000005-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/5.jsonl", 61005),
                    ("enoent_cmd", "codex", "51000006-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/6.jsonl", 61006),
                    ("reused_bash", "claude", "51000007-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/7.jsonl", 61007),
                    ("headless", "claude", "51000008-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/8.jsonl", 61008),
                    ("non_dir", "claude", "51000009-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/9.jsonl", 61009),
                    ("empty_proc", "claude", "51000010-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/10.jsonl", 61010),
                    ("zombie_empty", "codex", "51000011-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/11.jsonl", 61011),
                    ("zombie_stat", "claude", cl_sid_zombie, str(cl_tp_zombie), 61012),
                    ("dead_x", "codex", "51000013-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/13.jsonl", 61013),
                    ("stat_read_err", "codex", "51000014-aaaa-bbbb-cccc-ddddeeeeffff", "/tmp/14.jsonl", 61014),
                    ("cmd_only_perm", "codex", cx_sid_cmd_only, str(cx_tp_cmd_only), 61015),
                ]
                for key, cli_name, sid, tp, pid in specs:
                    p = session_registry.write_session_registry_entry(
                        rt, cli=cli_name, session_id=sid, jsonl_path=tp, cwd="/tmp/repo", agent_pid=pid
                    )
                    os.utime(p, (old_ts, old_ts))
                    entries[key] = p

                orig_stat = os.stat
                orig_read_text = Path.read_text
                orig_read_bytes = Path.read_bytes

                def _flaky_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
                    if Path(os.fspath(path)) == fake_proc / "61002":
                        raise PermissionError(errno.EACCES, "transient /proc stat permission error")
                    return orig_stat(path, *args, **kwargs)  # type: ignore[arg-type]

                def _flaky_read_text(self_p: Path, *args: object, **kwargs: object) -> str:
                    if self_p == fake_proc / "61003" / "comm":
                        raise OSError(errno.EIO, "transient /proc comm I/O error")
                    if self_p == fake_proc / "61014" / "stat":
                        raise PermissionError(errno.EACCES, "transient /proc stat read error")
                    return orig_read_text(self_p, *args, **kwargs)

                def _flaky_read_bytes(self_p: Path) -> bytes:
                    if self_p in (fake_proc / "61004" / "cmdline", fake_proc / "61015" / "cmdline"):
                        raise PermissionError(errno.EACCES, "transient /proc cmdline permission error")
                    return orig_read_bytes(self_p)

                with (
                    mock.patch.object(session_registry.os, "stat", side_effect=_flaky_stat),
                    mock.patch.object(Path, "read_text", autospec=True, side_effect=_flaky_read_text),
                    mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_flaky_read_bytes),
                ):
                    removed = session_registry.prune_stale_session_registry(
                        rt, now_ts=now_ts, proc_root=fake_proc
                    )

                # Preserved: live, stat_perm, comm_eio, cmd_perm, stat_read_err, cmd_only_perm (6)
                # Pruned: enoent_dir, enoent_cmd, reused_bash, headless, non_dir, empty_proc,
                #         zombie_empty, zombie_stat, dead_x (9)
                self.assertEqual(removed, 9)
                for kept in ("live", "stat_perm", "comm_eio", "cmd_perm", "stat_read_err", "cmd_only_perm"):
                    self.assertTrue(entries[kept].is_file(), f"expected {kept} to be preserved")
                for pruned in (
                    "enoent_dir",
                    "enoent_cmd",
                    "reused_bash",
                    "headless",
                    "non_dir",
                    "empty_proc",
                    "zombie_empty",
                    "zombie_stat",
                    "dead_x",
                ):
                    self.assertFalse(entries[pruned].exists(), f"expected {pruned} to be pruned")

                # Direct check: UID mismatch, malformed stat (no ')'), and empty cli
                self.assertEqual(
                    session_registry._probe_proc_cli_pid_state(
                        fake_proc, 61001, "", expected_uid=None
                    ),
                    "dead",
                )
                (fake_proc / "61001" / "stat").write_text("malformed-stat-no-rparen", encoding="utf-8")
                self.assertEqual(
                    session_registry._probe_proc_cli_pid_state(
                        fake_proc, 61001, "claude", expected_uid=None
                    ),
                    "alive",
                )
                fake_other_uid = SimpleNamespace(st_mode=stat.S_IFDIR | 0o555, st_uid=999999)
                with mock.patch.object(session_registry.os, "stat", return_value=fake_other_uid):
                    self.assertEqual(
                        session_registry._probe_proc_cli_pid_state(
                            fake_proc, 61001, "claude", expected_uid=1000
                        ),
                        "dead",
                    )

                # Red line 1: comm="codex" succeeds while cmdline ALONE raises EACCES ->
                # pruning keeps ('indeterminate'), routing & _classify_proc_cli MUST fail closed!
                def _flaky_cmdline_only(self_p: Path) -> bytes:
                    if self_p == fake_proc / "61015" / "cmdline":
                        raise PermissionError(errno.EACCES, "transient /proc cmdline error")
                    return orig_read_bytes(self_p)

                hint_cmd = TitleHint(
                    session_token=cx_sid_cmd_only[:8], is_full_uuid=False, cli="codex", explicit_cli=True
                )
                with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_flaky_cmdline_only):
                    self.assertIsNone(session_registry._classify_proc_cli(fake_proc / "61015"))
                    hit_cmd, verdict_cmd = session_registry._lookup_in_registry_detailed(
                        hint_cmd, [rt], home, fake_proc
                    )
                self.assertIsNone(hit_cmd)
                self.assertFalse(verdict_cmd.stale_exited)
                self.assertTrue(verdict_cmd.pid_unverified)

                # Red line 2: Zombie (Z) & empty-cmdline processes MUST be rejected by _classify_proc_cli & routing!
                self.assertIsNone(session_registry._classify_proc_cli(fake_proc / "61011"))
                self.assertIsNone(session_registry._classify_proc_cli(fake_proc / "61012"))
                self.assertIsNone(session_registry._classify_proc_cli(fake_proc / "61013"))
                # Re-write zombie registry entry to verify routing rejects it directly
                with mock.patch.object(session_registry, "_try_claim_prune_slot", return_value=False):
                    p_zombie_route = session_registry.write_session_registry_entry(
                        rt,
                        cli="claude",
                        session_id=cl_sid_zombie,
                        jsonl_path=str(cl_tp_zombie),
                        cwd="/tmp/repo",
                        agent_pid=61012,
                    )
                self.assertTrue(p_zombie_route.is_file())
                hint_z = TitleHint(
                    session_token=cl_sid_zombie[:8], is_full_uuid=False, cli="claude", explicit_cli=True
                )
                hit_z, verdict_z = session_registry._lookup_in_registry_detailed(
                    hint_z, [rt], home, fake_proc
                )
                self.assertIsNone(hit_z)
                self.assertTrue(verdict_z.stale_exited)

                # Red line 3: transient EACCES on /proc/<pid>/stat also fails closed on routing & _classify_proc_cli
                def _flaky_stat_text(self_p: Path, *args: object, **kwargs: object) -> str:
                    if self_p == fake_proc / "61014" / "stat":
                        raise PermissionError(errno.EACCES, "transient /proc stat error")
                    return orig_read_text(self_p, *args, **kwargs)

                with mock.patch.object(Path, "read_text", autospec=True, side_effect=_flaky_stat_text):
                    self.assertIsNone(session_registry._classify_proc_cli(fake_proc / "61014"))
                    self.assertEqual(
                        session_registry._probe_proc_cli_pid_state(
                            fake_proc, 61014, "codex", expected_uid=None
                        ),
                        "indeterminate",
                    )

                # Red line 4: transient EACCES on /proc/<pid>/comm fails closed on _classify_proc_cli
                def _flaky_comm_only(self_p: Path, *args: object, **kwargs: object) -> str:
                    if self_p == fake_proc / "61002" / "comm":
                        raise PermissionError(errno.EACCES, "transient /proc comm error")
                    return orig_read_text(self_p, *args, **kwargs)

                with mock.patch.object(Path, "read_text", autospec=True, side_effect=_flaky_comm_only):
                    self.assertIsNone(session_registry._classify_proc_cli(fake_proc / "61002"))

                # Red line 5: cross-UID /proc entry fails closed on routing
                hint_uid = TitleHint(
                    session_token=cl_sid_stat_err[:8], is_full_uuid=False, cli="claude", explicit_cli=True
                )

                def _other_uid_stat(path: object, *args: object, **kwargs: object) -> object:
                    if Path(os.fspath(path)) == fake_proc / "61002":
                        return fake_other_uid
                    return orig_stat(path, *args, **kwargs)  # type: ignore[arg-type]

                with (
                    mock.patch.object(session_registry, "_is_trusted_local_runtime_dir", return_value=True),
                    mock.patch.object(session_registry._os_compat, "current_posix_uid", return_value=1000),
                    mock.patch.object(session_registry.os, "stat", side_effect=_other_uid_stat),
                ):
                    hit_uid, verdict_uid = session_registry._lookup_in_registry_detailed(
                        hint_uid, [rt], home, fake_proc
                    )
                self.assertIsNone(hit_uid)
                self.assertTrue(verdict_uid.stale_exited)

    def test_prune_tristate_windows_and_macos_nonproc_and_strict_routing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-prune-nonproc-tristate-") as td:
            root = Path(td)
            home = root / "home"
            rt_win = root / "rt_win"
            rt_mac = root / "rt_mac"
            nonproc = root / "nonproc"
            home.mkdir()
            old_ts = 1_700_000_000.0
            now_ts = old_ts + 8 * 86400.0

            # --- Part A: Native Windows three-state pruning + strict routing ---
            cl_sid_ct_fail = "62000002-aaaa-bbbb-cccc-ddddeeeeffff"
            cl_sid_snap_fail = "62000003-aaaa-bbbb-cccc-ddddeeeeffff"
            cl_tp_ct = home / ".claude" / "projects" / "w" / f"{cl_sid_ct_fail}.jsonl"
            cl_tp_snap = home / ".claude" / "projects" / "w" / f"{cl_sid_snap_fail}.jsonl"
            _write_claude_jsonl(cl_tp_ct, cl_sid_ct_fail, r"C:\repos\App")
            _write_claude_jsonl(cl_tp_snap, cl_sid_snap_fail, r"C:\repos\App")

            win32_created: list[Path] = []
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(win32_created),
                ),
            ):
                win_specs = [
                    ("live", "claude", "62000001-aaaa-bbbb-cccc-ddddeeeeffff", str(cl_tp_ct), 71001, 1001001),
                    ("ct_zero", "claude", cl_sid_ct_fail, str(cl_tp_ct), 71002, 1001002),
                    ("snap_empty", "claude", cl_sid_snap_fail, str(cl_tp_snap), 71003, 1001003),
                    ("perm", "codex", "62000004-aaaa-bbbb-cccc-ddddeeeeffff", str(cl_tp_ct), 71004, 1001004),
                    ("gone", "codex", "62000005-aaaa-bbbb-cccc-ddddeeeeffff", str(cl_tp_ct), 71005, 1001005),
                    ("ct_mismatch", "claude", "62000006-aaaa-bbbb-cccc-ddddeeeeffff", str(cl_tp_ct), 71006, 1001006),
                    ("exe_mismatch", "claude", "62000007-aaaa-bbbb-cccc-ddddeeeeffff", str(cl_tp_ct), 71007, 1001007),
                    ("not_in_snap", "codex", "62000008-aaaa-bbbb-cccc-ddddeeeeffff", str(cl_tp_ct), 71008, 1001008),
                ]
                win_entries: dict[str, Path] = {}
                for key, cli_name, sid, tp, pid, ctime in win_specs:
                    p = session_registry.write_session_registry_entry(
                        rt_win,
                        cli=cli_name,
                        session_id=sid,
                        jsonl_path=tp,
                        cwd=r"C:\repos\App",
                        agent_pid=pid,
                        pid_created_at=ctime,
                    )
                    os.utime(p, (old_ts, old_ts))
                    win_entries[key] = p

                def _win_liveness(pid: int) -> str:
                    if pid == 71004:
                        return "perm"
                    if pid == 71005:
                        return "gone"
                    return "alive"

                def _win_ctime(pid: int) -> int:
                    if pid == 71002:
                        return 0  # transient GetProcessTimes failure
                    if pid == 71006:
                        return 9999999  # confirmed PID reuse (creation time mismatch)
                    return 1001000 + (pid - 71000)

                def _win_snapshot_for_prune() -> dict[int, tuple[int, str]]:
                    # Return empty only when called for 71003; tracked via current_pid
                    if snap_pid[0] == 71003:
                        return {}
                    return {
                        71001: (1, "claude.exe"),
                        71002: (1, "claude.exe"),
                        71006: (1, "claude.exe"),
                        71007: (1, "notepad.exe"),
                        # 71008 intentionally absent from live snapshot
                    }

                snap_pid = [0]
                orig_probe_win = _os_compat.probe_windows_cli_process

                def _wrap_probe_win(pid: int, expected_cli: str, *, expected_created_at: int = 0) -> str:
                    snap_pid[0] = pid
                    return orig_probe_win(pid, expected_cli, expected_created_at=expected_created_at)

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", side_effect=_win_liveness),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", side_effect=_win_ctime),
                    mock.patch.object(
                        _os_compat, "_snapshot_windows_process_parents", side_effect=_win_snapshot_for_prune
                    ),
                    mock.patch.object(_os_compat, "probe_windows_cli_process", side_effect=_wrap_probe_win),
                ):
                    removed_win = session_registry.prune_stale_session_registry(
                        rt_win, now_ts=now_ts, proc_root=nonproc
                    )

                self.assertEqual(removed_win, 4)
                for kept in ("live", "ct_zero", "snap_empty", "perm"):
                    self.assertTrue(win_entries[kept].is_file(), f"Windows {kept} must be preserved")
                for pruned in ("gone", "ct_mismatch", "exe_mismatch", "not_in_snap"):
                    self.assertFalse(win_entries[pruned].exists(), f"Windows {pruned} must be pruned")

                # Red line: routing lookup MUST fail closed on transient creation-time=0 and empty snapshot!
                for tok, liveness, ctime, table in (
                    (cl_sid_ct_fail[:8], "alive", 0, {71002: (1, "claude.exe")}),
                    (cl_sid_snap_fail[:8], "alive", 1001003, {}),
                ):
                    hint = TitleHint(session_token=tok, is_full_uuid=False, cli="claude", explicit_cli=True)
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value=liveness),
                        mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=ctime),
                        mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=table),
                    ):
                        hit, verdict = session_registry._lookup_in_registry_detailed(
                            hint, [rt_win], home, nonproc
                        )
                    self.assertIsNone(hit)
                    self.assertTrue(verdict.stale_exited)

                # Invalid inputs to probe_windows_cli_process -> confirmed dead
                self.assertEqual(
                    _os_compat.probe_windows_cli_process(0, "claude", expected_created_at=1), "dead"
                )
                self.assertEqual(
                    _os_compat.probe_windows_cli_process(71001, "claude", expected_created_at=0), "dead"
                )
                self.assertEqual(
                    _os_compat.probe_windows_cli_process(71001, "unknown", expected_created_at=1), "dead"
                )

            # --- Part B: macOS / non-/proc POSIX three-state pruning ---
            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                mac_specs = [
                    ("live", "codex", "63000001-aaaa-bbbb-cccc-ddddeeeeffff", 81001),
                    ("ps_timeout", "codex", "63000002-aaaa-bbbb-cccc-ddddeeeeffff", 81002),
                    ("ps_vanished", "codex", "63000003-aaaa-bbbb-cccc-ddddeeeeffff", 81003),
                    ("reused_zsh", "codex", "63000004-aaaa-bbbb-cccc-ddddeeeeffff", 81004),
                    ("dead", "codex", "63000005-aaaa-bbbb-cccc-ddddeeeeffff", 81005),
                    ("other_uid", "codex", "63000006-aaaa-bbbb-cccc-ddddeeeeffff", 81006),
                ]
                mac_entries: dict[str, Path] = {}
                for key, cli_name, sid, pid in mac_specs:
                    p = session_registry.write_session_registry_entry(
                        rt_mac,
                        cli=cli_name,
                        session_id=sid,
                        jsonl_path=f"/tmp/{key}.jsonl",
                        cwd="/tmp/repo",
                        agent_pid=pid,
                    )
                    os.utime(p, (old_ts, old_ts))
                    mac_entries[key] = p

                vanish_calls = [0]

                def _mac_liveness(pid: int) -> str:
                    if pid == 81005:
                        return "gone"
                    if pid == 81006:
                        return "perm"
                    if pid == 81003:
                        vanish_calls[0] += 1
                        return "alive" if vanish_calls[0] == 1 else "gone"
                    return "alive"

                def _mac_ps(pid: int) -> tuple[str, int, str, list[str], bool] | None:
                    if pid == 81001:
                        return ("codex", 1, "/dev/ttys001", ["codex"], True)
                    if pid == 81004:
                        return ("zsh", 1, "/dev/ttys002", ["-zsh"], True)
                    return None  # 81002 transient ps failure; 81003 exited between kill and ps

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", side_effect=_mac_liveness),
                    mock.patch.object(session_registry, "ps_proc_info", side_effect=_mac_ps),
                ):
                    removed_mac = session_registry.prune_stale_session_registry(
                        rt_mac, now_ts=now_ts, proc_root=None
                    )
                    self.assertEqual(session_registry._probe_nonproc_cli_pid_state(81001, ""), "dead")

                self.assertEqual(removed_mac, 4)
                self.assertTrue(mac_entries["live"].is_file())
                self.assertTrue(mac_entries["ps_timeout"].is_file())
                for pruned in ("ps_vanished", "reused_zsh", "dead", "other_uid"):
                    self.assertFalse(mac_entries[pruned].exists(), f"macOS {pruned} must be pruned")

                # --- Part C: macOS / non-/proc POSIX routing MUST strictly verify CLI identity ---
                cl_sid_mac = "64000001-aaaa-bbbb-cccc-ddddeeeeffff"
                cl_tp_mac = home / ".claude" / "projects" / "mac" / f"{cl_sid_mac}.jsonl"
                _write_claude_jsonl(cl_tp_mac, cl_sid_mac, "/tmp/repo")
                session_registry.write_session_registry_entry(
                    rt_mac,
                    cli="claude",
                    session_id=cl_sid_mac,
                    jsonl_path=str(cl_tp_mac),
                    cwd="/tmp/repo",
                    agent_pid=82001,
                )
                mac_hint = TitleHint(
                    session_token=cl_sid_mac[:8], is_full_uuid=False, cli="claude", explicit_cli=True
                )
                # 1) PID reused as zsh -> stale_exited; 2) cross-UID perm -> stale_exited;
                # 3) ps returns None ('indeterminate') -> pid_unverified (conservative no-guess, not stale_exited)
                for liveness_val, ps_val, exp_stale, exp_unverified in (
                    ("alive", ("zsh", 1, "/dev/ttys002", ["-zsh"], True), True, False),
                    ("perm", ("claude", 1, "/dev/ttys002", ["claude"], True), True, False),
                    ("alive", None, False, True),
                ):
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value=liveness_val),
                        mock.patch.object(session_registry, "ps_proc_info", return_value=ps_val),
                    ):
                        hit_bad, verdict_bad = session_registry._lookup_in_registry_detailed(
                            mac_hint, [rt_mac], home, nonproc
                        )
                    self.assertIsNone(hit_bad)
                    self.assertEqual(verdict_bad.stale_exited, exp_stale)
                    self.assertEqual(verdict_bad.pid_unverified, exp_unverified)

                # 4) Positive control: same-user live interactive claude -> accepted with a SINGLE ps call
                ps_calls: list[int] = []

                def _counting_ps(pid: int) -> tuple[str, int, str, list[str], bool]:
                    ps_calls.append(pid)
                    return ("claude", 1, "/dev/ttys001", ["claude"], True)

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_registry, "ps_proc_info", side_effect=_counting_ps),
                ):
                    hit_ok, verdict_ok = session_registry._lookup_in_registry_detailed(
                        mac_hint, [rt_mac], home, nonproc
                    )
                self.assertIsNotNone(hit_ok)
                self.assertFalse(verdict_ok.stale_exited)
                self.assertEqual(ps_calls, [82001])

                # 5) Reusing known_cli_by_pid avoids spawning ps, yet MUST still verify same-user liveness
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(
                        session_registry, "ps_proc_info", side_effect=AssertionError("must reuse known_cli_by_pid")
                    ),
                ):
                    hit_cached, _ = session_registry._lookup_in_registry_detailed(
                        mac_hint, [rt_mac], home, nonproc, known_cli_by_pid={82001: "claude"}
                    )
                    hit_wrong_cached, verdict_wrong_cached = session_registry._lookup_in_registry_detailed(
                        mac_hint, [rt_mac], home, nonproc, known_cli_by_pid={82001: "codex"}
                    )
                self.assertIsNotNone(hit_cached)
                self.assertIsNone(hit_wrong_cached)
                self.assertTrue(verdict_wrong_cached.stale_exited)

                for bad_liveness in ("perm", "gone"):
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value=bad_liveness),
                        mock.patch.object(
                            session_registry,
                            "ps_proc_info",
                            side_effect=AssertionError("must not spawn ps on cached PID"),
                        ),
                    ):
                        hit_bad_cache, verdict_bad_cache = session_registry._lookup_in_registry_detailed(
                            mac_hint, [rt_mac], home, nonproc, known_cli_by_pid={82001: "claude"}
                        )
                        tty_hit_bad, _ = session_registry._lookup_tty_in_registry(
                            "/dev/ttys001",
                            {82001},
                            {"claude"},
                            [rt_mac],
                            home,
                            nonproc,
                            known_cli_by_pid={82001: "claude"},
                        )
                    self.assertIsNone(hit_bad_cache, f"known_cli_by_pid must reject {bad_liveness}")
                    self.assertTrue(verdict_bad_cache.stale_exited)
                    self.assertIsNone(tty_hit_bad, f"tty known_cli_by_pid must reject {bad_liveness}")

    def test_r2_remote_agy_eacces_claude_exclusive_claim_linux_spaced_path_and_ps_memo(self) -> None:
        """Regressions for R2 P1-1..P2-2: remote agy EACCES, Claude claim protection, Linux spaced path & ps memo."""
        from agent_voice_input import _remote_probe, session_discovery

        with tempfile.TemporaryDirectory(prefix="avi-r2-reg-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            proc = root / "proc"
            proj = root / "repo"
            nonproc = root / "nonproc"
            for d in (home, proc, proj):
                d.mkdir(parents=True)

            # --- 1. P1-1: _classify_proc_cli returns None on missing cmdline (FileNotFoundError),
            #        and remote agy lock owner EACCES on cmdline/stat returns owner_unverified -> hard_reject ---
            p_missing_cmd = proc / "300"
            p_missing_cmd.mkdir()
            (p_missing_cmd / "comm").write_text("agy\n", encoding="utf-8")
            self.assertIsNone(_remote_probe._classify_proc_cli(p_missing_cmd))
            self.assertEqual(_remote_probe._classify_proc_cli_with_status(p_missing_cmd), ("gone", None))

            cid_a = "77771111-1111-4111-8111-111111111111"
            pres_dir = home / ".gemini" / "antigravity-cli" / "presence"
            pres_dir.mkdir(parents=True)
            lock_a = pres_dir / f"{cid_a}.lock"
            lock_a.write_text("", encoding="utf-8")
            tp_a = _write_agy_transcript(home, cid_a, str(proj))

            # Process P (301) released lock_a; Process Q (302) currently holds lock_a in fd/5
            p301 = proc / "301"
            (p301 / "fd").mkdir(parents=True)
            (p301 / "stat").write_text("301 (agy) S 1 1 1 0 -1\n", encoding="utf-8")
            (p301 / "comm").write_text("agy\n", encoding="utf-8")
            (p301 / "cmdline").write_bytes(b"agy\x00")
            p302 = proc / "302"
            (p302 / "fd").mkdir(parents=True)
            (p302 / "stat").write_text("302 (agy) S 1 1 1 0 -1\n", encoding="utf-8")
            (p302 / "comm").write_text("agy\n", encoding="utf-8")
            (p302 / "cmdline").write_bytes(b"agy\x00")
            if os.name != "nt":
                os.symlink(str(lock_a), p302 / "fd" / "5")
                os.symlink(str(proj), p302 / "cwd")

            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                session_registry.write_session_registry_entry(
                    rt, cli="agy", session_id=cid_a, jsonl_path=str(tp_a), cwd=str(proj), agent_pid=301
                )

            orig_read_bytes = Path.read_bytes
            orig_read_text = Path.read_text

            def _p301_cmdline_eacces(self_p: Path) -> bytes:
                if self_p == p301 / "cmdline":
                    raise PermissionError(errno.EACCES, "cmdline denied")
                return orig_read_bytes(self_p)

            def _p301_stat_eacces(self_p: Path, *args: object, **kwargs: object) -> str:
                if self_p == p301 / "stat":
                    raise PermissionError(errno.EACCES, "stat denied")
                return orig_read_text(self_p, *args, **kwargs)

            with (
                mock.patch.object(_remote_probe, "_is_trusted_runtime_dir", return_value=True),
                mock.patch.object(_remote_probe, "_read_trusted_registry_json", side_effect=session_registry._read_trusted_local_registry_json),
                mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True),
                mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_p301_cmdline_eacces),
            ):
                self.assertEqual(
                    _remote_probe._inspect_remote_agy_lock(home, proc, cid_a, 301),
                    "owner_unverified",
                )
                self.assertEqual(
                    session_discovery._inspect_agy_root_meta(cid_a, home, proc, owner_pid=301)[0],
                    "owner_unverified",
                )
                self.assertIsNone(
                    _remote_probe._lookup_by_token(cid_a[:8], "agy", True, home, proc, [rt], {})
                )

            with (
                mock.patch.object(_remote_probe, "_is_trusted_runtime_dir", return_value=True),
                mock.patch.object(_remote_probe, "_read_trusted_registry_json", side_effect=session_registry._read_trusted_local_registry_json),
                mock.patch.object(Path, "read_text", autospec=True, side_effect=_p301_stat_eacces),
            ):
                self.assertEqual(
                    _remote_probe._inspect_remote_agy_lock(home, proc, cid_a, 301),
                    "owner_unverified",
                )
                self.assertIsNone(
                    _remote_probe._lookup_by_token(cid_a[:8], "agy", True, home, proc, [rt], {})
                )

            # Lock file gone -> _validate_remote_registry_entry still returns hard_reject on P cmdline EACCES
            lock_a.unlink()
            rec_a = {"session_id": cid_a, "jsonl_path": str(tp_a), "cwd": str(proj), "agent_pid": 301}
            with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_p301_cmdline_eacces):
                cand_a, reason_a, _ = _remote_probe._validate_remote_registry_entry(
                    "agy", cid_a, rec_a, home, proc, {}, matched_by="remote_registry"
                )
            self.assertIsNone(cand_a)
            self.assertEqual(reason_a, "hard_reject")

            # --- 2. P1-2: Claude exclusive claim protection keeps 'indeterminate' across macOS/Linux/Windows
            #        and blocks fresh window Q from stealing P's session via mtime fallback ---
            rt_cl = root / "rt_cl"
            cl_sid_p = "88881111-2222-3333-4444-555566667777"
            cl_sid_dead = "88882222-2222-3333-4444-555566667777"
            cl_proj_dir = (
                home / ".claude" / "projects" / session_discovery.encode_claude_project_dir(str(proj))[0]
            )
            cl_tp_p = cl_proj_dir / f"{cl_sid_p}.jsonl"
            _write_claude_jsonl(cl_tp_p, cl_sid_p, str(proj))
            now_t = time.time()
            os.utime(cl_tp_p, (now_t, now_t))

            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                session_registry.write_session_registry_entry(
                    rt_cl, cli="claude", session_id=cl_sid_p, jsonl_path=str(cl_tp_p), cwd=str(proj), agent_pid=83001
                )
                session_registry.write_session_registry_entry(
                    rt_cl, cli="claude", session_id=cl_sid_dead, jsonl_path=str(cl_tp_p), cwd=str(proj), agent_pid=83002
                )

                # macOS: PID 83001 alive + ps returns None ('indeterminate') -> KEPT in claimed;
                # PID 83002 gone ('dead') -> EXCLUDED!
                def _cl_live(pid: int) -> str:
                    return "alive" if pid == 83001 else "gone"

                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", side_effect=_cl_live),
                    mock.patch.object(session_registry, "ps_proc_info", return_value=None),
                ):
                    claimed_mac = session_registry._collect_live_claimed_claude_sids([rt_cl], nonproc)
                self.assertEqual(claimed_mac, {cl_sid_p: 83001})

                # Fresh window Q (PID 83999) in same repo MUST NOT steal P's session via mtime!
                stolen = session_discovery._find_storage_session_for_cli(
                    "claude",
                    home=home,
                    proc_root=nonproc,
                    eff_cwd=str(proj),
                    window_title="claude",
                    agent_pid=83999,
                    matched_by="tty_ps",
                    claimed_claude_sids=claimed_mac,
                    proc_start_ts=now_t - 5.0,
                )
                self.assertIsNone(stolen)

                # Linux /proc: cmdline EACCES ('indeterminate') -> KEPT in claimed
                p83001 = proc / "83001"
                p83001.mkdir()
                (p83001 / "comm").write_text("claude\n", encoding="utf-8")
                (p83001 / "cmdline").write_bytes(b"claude\x00")

                def _p83001_eacces(self_p: Path) -> bytes:
                    if self_p == p83001 / "cmdline":
                        raise PermissionError(errno.EACCES, "transient cmdline error")
                    return orig_read_bytes(self_p)

                with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_p83001_eacces):
                    claimed_linux = session_registry._collect_live_claimed_claude_sids([rt_cl], proc)
                self.assertEqual(claimed_linux, {cl_sid_p: 83001})

            # Windows: get_windows_process_creation_time == 0 ('indeterminate') -> KEPT in claimed
            rt_cl_win = root / "rt_cl_win"
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd([]),
                ),
            ):
                session_registry.write_session_registry_entry(
                    rt_cl_win,
                    cli="claude",
                    session_id=cl_sid_p,
                    jsonl_path=str(cl_tp_p),
                    cwd=str(proj),
                    agent_pid=83001,
                    pid_created_at=999111,
                )
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=0),
                ):
                    claimed_win = session_registry._collect_live_claimed_claude_sids([rt_cl_win], nonproc)
                self.assertEqual(claimed_win, {cl_sid_p: 83001})

            # --- 3. P2-1: Linux TTY routing skips ps-based known_cli_by_pid pre-filter
            #        so spaced executable paths (/opt/CLI Tools/claude) validate via /proc ---
            rt_sp = root / "rt_sp"
            sp_sid = "89891111-2222-3333-4444-555566667777"
            sp_tp = cl_proj_dir / f"{sp_sid}.jsonl"
            _write_claude_jsonl(sp_tp, sp_sid, str(proj))
            p63001 = proc / "63001"
            p63001.mkdir()
            (p63001 / "comm").write_text("claude\n", encoding="utf-8")
            (p63001 / "cmdline").write_bytes(b"/opt/CLI Tools/claude\x00")
            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                session_registry.write_session_registry_entry(
                    rt_sp,
                    cli="claude",
                    session_id=sp_sid,
                    jsonl_path=str(sp_tp),
                    cwd=str(proj),
                    tty="/dev/pts/9",
                    agent_pid=63001,
                )
                # Simulate ps failing to classify spaced argv[0] -> interactive_agents=[] while live_pids={63001}
                with mock.patch.object(
                    session_registry,
                    "_list_tty_processes_detailed",
                    return_value=({63001}, [], False, {}, {}, []),
                ):
                    sp_hit, sp_stop, _ = session_registry._resolve_by_window_tty_detailed(
                        "/dev/pts/9",
                        norm_cwd=str(proj),
                        window_title="claude",
                        runtime_dirs=[rt_sp],
                        home=home,
                        proc_root=proc,
                    )
                self.assertTrue(sp_stop)
                self.assertIsNotNone(sp_hit)
                assert sp_hit is not None
                self.assertEqual((sp_hit.session_id, sp_hit.matched_by), (sp_sid, "tty_registry"))

            # --- 4. P2-2: macOS single-turn per-PID memoization across 5 records + title lookup <= 1 ps call ---
            rt_memo = root / "rt_memo"
            memo_sids: list[str] = []
            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                for idx in range(5):
                    sid_i = f"{(0x91000000 + idx):08x}-2222-3333-4444-555566667777"
                    tp_i = cl_proj_dir / f"{sid_i}.jsonl"
                    _write_claude_jsonl(tp_i, sid_i, str(proj))
                    session_registry.write_session_registry_entry(
                        rt_memo,
                        cli="claude",
                        session_id=sid_i,
                        jsonl_path=str(tp_i),
                        cwd=str(proj),
                        agent_pid=84001,
                    )
                    memo_sids.append(sid_i)

                ps_seen: list[int] = []

                def _memo_ps(pid: int) -> tuple[str, int, str, list[str], bool]:
                    ps_seen.append(pid)
                    return ("claude", 1, "/dev/ttys009", ["claude"], True)

                shared_cache: dict[tuple[int, str], str] = {}
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_registry, "ps_proc_info", side_effect=_memo_ps),
                ):
                    claimed_memo = session_registry._collect_live_claimed_claude_sids(
                        [rt_memo], nonproc, pid_state_cache=shared_cache
                    )
                    hint_memo = TitleHint(
                        session_token=memo_sids[0][:8], is_full_uuid=False, cli="claude", explicit_cli=True
                    )
                    hit_memo, _ = session_registry._lookup_in_registry_detailed(
                        hint_memo, [rt_memo], home, nonproc, pid_state_cache=shared_cache
                    )
                self.assertEqual(len(claimed_memo), 5)
                self.assertIsNotNone(hit_memo)
                self.assertEqual(ps_seen, [84001])

                # Reusing known_cli_by_pid in _collect_live_claimed_claude_sids invokes 0 ps calls
                with (
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(
                        session_registry, "ps_proc_info", side_effect=AssertionError("must reuse known_cli_by_pid")
                    ),
                ):
                    claimed_snap = session_registry._collect_live_claimed_claude_sids(
                        [rt_memo], nonproc, known_cli_by_pid={84001: "claude"}
                    )
                self.assertEqual(len(claimed_snap), 5)

    def test_session_registry_r3_seam_guards_and_cache_recheck(self) -> None:
        """Round-3 seam guards: local untagged TTY agy EACCES, remote Claude claim error,
        cached 'alive' live re-check, and tmux pid_state_cache reuse."""
        from agent_voice_input import _remote_probe
        from agent_voice_input import _tmux

        with tempfile.TemporaryDirectory(prefix="avi-r3-seam-") as td:
            root = Path(td)
            home = root / "home"
            proc = root / "proc"
            proj = root / "repo"
            nonproc = root / "nonproc"
            for d in (home, proc, proj):
                d.mkdir(parents=True)

            orig_read_bytes = Path.read_bytes
            orig_read_text = Path.read_text

            # --- 1. P1-1: Local untagged TTY agy stat/cmdline EACCES preserves agy_owner_unverified
            #        and blocks tty_ps global lock fallback from stealing another window Q ---
            rt_agy = root / "rt_agy"
            cid_q = "a3a31111-1111-4111-8111-111111111111"
            pres_dir = home / ".gemini" / "antigravity-cli" / "presence"
            pres_dir.mkdir(parents=True)
            (pres_dir / f"{cid_q}.lock").write_text("", encoding="utf-8")
            tp_q = _write_agy_transcript(home, cid_q, str(proj))

            p70101 = proc / "70101"
            p70101.mkdir()
            (p70101 / "stat").write_text("70101 (agy) S 1 1 1 0 -1\n", encoding="utf-8")
            (p70101 / "comm").write_text("agy\n", encoding="utf-8")
            (p70101 / "cmdline").write_bytes(b"agy\x00")

            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                session_registry.write_session_registry_entry(
                    rt_agy,
                    cli="agy",
                    session_id=cid_q,
                    jsonl_path=str(tp_q),
                    cwd=str(proj),
                    tty="/dev/pts/1",
                    agent_pid=70101,
                )

                # Control: unhooked (empty runtime_dirs) DOES hit Q via global presence/*.lock
                with (
                    mock.patch.object(
                        session_registry,
                        "_list_tty_processes_detailed",
                        return_value=({70101}, [(70101, "agy")], False, {}, {}, []),
                    ),
                    mock.patch.object(session_registry, "_read_proc_cwd", return_value=str(proj)),
                    mock.patch.object(session_discovery, "_query_pid_agy_lock_cids", return_value=[]),
                    mock.patch.object(
                        session_discovery,
                        "_collect_open_agy_presence_cids",
                        return_value=(True, {cid_q: (70102, str(proj), 0.0)}),
                    ),
                ):
                    ctrl_hit, ctrl_stop, _ = session_registry._resolve_by_window_tty_detailed(
                        "/dev/pts/1",
                        norm_cwd=str(proj),
                        window_title="agy",
                        runtime_dirs=[],
                        home=home,
                        proc_root=proc,
                    )
                self.assertTrue(ctrl_stop)
                self.assertIsNotNone(ctrl_hit)
                assert ctrl_hit is not None
                self.assertEqual((ctrl_hit.session_id, ctrl_hit.matched_by), (cid_q, "tty_ps"))

                # With P registered and stat OR cmdline EACCES -> blocks global fallback to Q!
                def _p70101_stat_eacces(self_p: Path, *args: object, **kwargs: object) -> str:
                    if self_p == p70101 / "stat":
                        raise PermissionError(errno.EACCES, "stat denied")
                    return orig_read_text(self_p, *args, **kwargs)

                def _p70101_cmd_eacces(self_p: Path) -> bytes:
                    if self_p == p70101 / "cmdline":
                        raise PermissionError(errno.EACCES, "cmdline denied")
                    return orig_read_bytes(self_p)

                for patch_ctx in (
                    mock.patch.object(Path, "read_text", autospec=True, side_effect=_p70101_stat_eacces),
                    mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_p70101_cmd_eacces),
                ):
                    with (
                        patch_ctx,
                        mock.patch.object(
                            session_registry,
                            "_list_tty_processes_detailed",
                            return_value=({70101}, [(70101, "agy")], False, {}, {}, []),
                        ),
                        mock.patch.object(session_registry, "_read_proc_cwd", return_value=str(proj)),
                        mock.patch.object(session_discovery, "_query_pid_agy_lock_cids", return_value=[]),
                        mock.patch.object(
                            session_discovery,
                            "_collect_open_agy_presence_cids",
                            return_value=(True, {cid_q: (70102, str(proj), 0.0)}),
                        ),
                    ):
                        blk_hit, blk_stop, _ = session_registry._resolve_by_window_tty_detailed(
                            "/dev/pts/1",
                            norm_cwd=str(proj),
                            window_title="agy",
                            runtime_dirs=[rt_agy],
                            home=home,
                            proc_root=proc,
                        )
                        self.assertIsNone(blk_hit)
                        self.assertTrue(blk_stop)

                        hint_agy = TitleHint(
                            session_token=cid_q[:8], is_full_uuid=False, cli="agy", explicit_cli=True
                        )
                        reg_hit_agy, reg_v_agy = session_registry._lookup_in_registry_detailed(
                            hint_agy, [rt_agy], home, proc
                        )
                        self.assertIsNone(reg_hit_agy)
                        self.assertTrue(reg_v_agy.agy_owner_unverified)
                        self.assertTrue(reg_v_agy.blocks_agy_global_lock_fallback)

            # --- 2. P1-2: Remote _collect_remote_claimed_claude_sids preserves SID on cmdline/stat EACCES
            #        and blocks fresh window Q from stealing P's session via _scan_proc_candidates ---
            rt_rem = root / "rt_rem"
            cl_proj_dir = (
                home / ".claude" / "projects" / session_discovery.encode_claude_project_dir(str(proj))[0]
            )
            cl_proj_dir.mkdir(parents=True)
            cl_sid_p = "b3b31111-1111-4111-8111-111111111111"
            cl_sid_dead = "b3b32222-2222-4222-8222-222222222222"
            tp_p = cl_proj_dir / f"{cl_sid_p}.jsonl"
            tp_dead = cl_proj_dir / f"{cl_sid_dead}.jsonl"
            _write_claude_jsonl(tp_p, cl_sid_p, str(proj))
            _write_claude_jsonl(tp_dead, cl_sid_dead, str(proj))

            p70201 = proc / "70201"
            p70201.mkdir()
            (p70201 / "stat").write_text("70201 (claude) S 1 1 1 0 -1\n", encoding="utf-8")
            (p70201 / "comm").write_text("claude\n", encoding="utf-8")
            (p70201 / "cmdline").write_bytes(b"claude\x00")
            p70203 = proc / "70203"
            (p70203 / "fd").mkdir(parents=True)
            (p70203 / "stat").write_text("70203 (claude) S 1 1 1 0 -1\n", encoding="utf-8")
            (p70203 / "comm").write_text("claude\n", encoding="utf-8")
            (p70203 / "cmdline").write_bytes(b"claude\x00")

            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                session_registry.write_session_registry_entry(
                    rt_rem, cli="claude", session_id=cl_sid_p, jsonl_path=str(tp_p), cwd=str(proj), agent_pid=70201
                )
                session_registry.write_session_registry_entry(
                    rt_rem,
                    cli="claude",
                    session_id=cl_sid_dead,
                    jsonl_path=str(tp_dead),
                    cwd=str(proj),
                    agent_pid=70202,
                )

            def _p70201_cmd_eacces(self_p: Path) -> bytes:
                if self_p == p70201 / "cmdline":
                    raise PermissionError(errno.EACCES, "remote cmdline denied")
                return orig_read_bytes(self_p)

            def _p70201_stat_eacces(self_p: Path, *args: object, **kwargs: object) -> str:
                if self_p == p70201 / "stat":
                    raise PermissionError(errno.EACCES, "remote stat denied")
                return orig_read_text(self_p, *args, **kwargs)

            def _fake_rem_readlink(p: Path) -> str:
                if p == p70203 / "cwd":
                    return str(proj)
                return ""

            for patch_ctx in (
                mock.patch.object(Path, "read_bytes", autospec=True, side_effect=_p70201_cmd_eacces),
                mock.patch.object(Path, "read_text", autospec=True, side_effect=_p70201_stat_eacces),
            ):
                with (
                    patch_ctx,
                    mock.patch.object(_remote_probe, "_is_trusted_runtime_dir", return_value=True),
                    mock.patch.object(
                        _remote_probe,
                        "_read_trusted_registry_json",
                        side_effect=session_registry._read_trusted_local_registry_json,
                    ),
                    mock.patch.object(_remote_probe, "_readlink_clean", side_effect=_fake_rem_readlink),
                ):
                    rem_claimed = _remote_probe._collect_remote_claimed_claude_sids(proc, [rt_rem])
                    self.assertEqual(rem_claimed, {cl_sid_p: 70201})
                    q_cands = _remote_probe._scan_proc_candidates(
                        home, proc, allowed_pids={70203}, rt_dirs=[rt_rem]
                    )
                    self.assertEqual([c["session_id"] for c in q_cands], [cl_sid_dead])

            # --- 3. P1-3: pid_state_cache hitting 'alive' re-checks live status and rejects immediately
            #        when PID exits ('gone') or flips to cross-UID ('perm') ---
            rt_cache = root / "rt_cache"
            sid_c1 = "c3c31111-1111-4111-8111-111111111111"
            sid_c2 = "c3c32222-2222-4222-8222-222222222222"
            tp_c1 = cl_proj_dir / f"{sid_c1}.jsonl"
            tp_c2 = cl_proj_dir / f"{sid_c2}.jsonl"
            _write_claude_jsonl(tp_c1, sid_c1, str(proj))
            _write_claude_jsonl(tp_c2, sid_c2, str(proj))

            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                session_registry.write_session_registry_entry(
                    rt_cache,
                    cli="claude",
                    session_id=sid_c1,
                    jsonl_path=str(tp_c1),
                    cwd=str(proj),
                    tty="/dev/ttys011",
                    agent_pid=70301,
                )
                session_registry.write_session_registry_entry(
                    rt_cache,
                    cli="claude",
                    session_id=sid_c2,
                    jsonl_path=str(tp_c2),
                    cwd=str(proj),
                    tty="/dev/pts/11",
                    agent_pid=70302,
                )

                # macOS / non-proc: warm cache -> flip liveness to gone / perm -> 0 extra ps calls, immediate reject
                for flipped in ("gone", "perm"):
                    mac_cache: dict[tuple[int, str], str] = {}
                    ps_calls: list[int] = []
                    live_state = ["alive"]

                    def _ps_c(pid: int, seen=ps_calls) -> tuple[str, int, str, list[str], bool]:
                        seen.append(pid)
                        return ("claude", 1, "/dev/ttys011", ["claude"], True)

                    with (
                        mock.patch.object(
                            _os_compat, "probe_pid_liveness", side_effect=lambda _p, ls=live_state: ls[0]
                        ),
                        mock.patch.object(session_registry, "ps_proc_info", side_effect=_ps_c),
                    ):
                        claimed_c = session_registry._collect_live_claimed_claude_sids(
                            [rt_cache], nonproc, pid_state_cache=mac_cache
                        )
                        self.assertIn(sid_c1, claimed_c)
                        self.assertEqual(mac_cache.get((70301, "claude")), "alive")
                        self.assertEqual(ps_calls.count(70301), 1)

                        live_state[0] = flipped
                        hint_c1 = TitleHint(
                            session_token=sid_c1[:8], is_full_uuid=False, cli="claude", explicit_cli=True
                        )
                        hit_c1, verdict_c1 = session_registry._lookup_in_registry_detailed(
                            hint_c1, [rt_cache], home, nonproc, pid_state_cache=mac_cache
                        )
                        self.assertIsNone(hit_c1)
                        self.assertTrue(verdict_c1.stale_exited)
                        self.assertEqual(mac_cache.get((70301, "claude")), "dead")
                        self.assertEqual(ps_calls.count(70301), 1)

                        # TTY lookup path also rejects stale cached 'alive' with 0 extra ps calls
                        mac_cache[(70301, "claude")] = "alive"
                        tty_hit_c1, _ = session_registry._lookup_tty_in_registry(
                            "/dev/ttys011",
                            set(),
                            set(),
                            [rt_cache],
                            home,
                            nonproc,
                            pid_state_cache=mac_cache,
                        )
                        self.assertIsNone(tty_hit_c1)
                        self.assertEqual(mac_cache.get((70301, "claude")), "dead")
                        self.assertEqual(ps_calls.count(70301), 1)

                # Linux /proc: warm cache -> remove /proc/70302 -> immediate reject + cache refreshed to 'dead'
                p70302 = proc / "70302"
                p70302.mkdir()
                (p70302 / "comm").write_text("claude\n", encoding="utf-8")
                (p70302 / "cmdline").write_bytes(b"claude\x00")
                lin_cache: dict[tuple[int, str], str] = {}
                claimed_lin = session_registry._collect_live_claimed_claude_sids(
                    [rt_cache], proc, pid_state_cache=lin_cache
                )
                self.assertIn(sid_c2, claimed_lin)
                self.assertEqual(lin_cache.get((70302, "claude")), "alive")

                shutil.rmtree(p70302)
                hint_c2 = TitleHint(
                    session_token=sid_c2[:8], is_full_uuid=False, cli="claude", explicit_cli=True
                )
                hit_c2, verdict_c2 = session_registry._lookup_in_registry_detailed(
                    hint_c2, [rt_cache], home, proc, pid_state_cache=lin_cache
                )
                self.assertIsNone(hit_c2)
                self.assertTrue(verdict_c2.stale_exited)
                self.assertEqual(lin_cache.get((70302, "claude")), "dead")

            # --- 4. P2-1: tmux path reuses rctx.pid_state_cache without duplicate ps calls ---
            rt_tmux = root / "rt_tmux"
            sid_tm = "d3d31111-1111-4111-8111-111111111111"
            tp_tm = cl_proj_dir / f"{sid_tm}.jsonl"
            _write_claude_jsonl(tp_tm, sid_tm, str(proj))
            with mock.patch.object(session_registry._os_compat, "is_wsl_or_posix_host", return_value=True):
                session_registry.write_session_registry_entry(
                    rt_tmux,
                    cli="claude",
                    session_id=sid_tm,
                    jsonl_path=str(tp_tm),
                    cwd=str(proj),
                    tty="/dev/ttys012",
                    tmux_pane="%1",
                    tmux_socket="/tmp/tmux-r3/default",
                    agent_pid=70401,
                )

                snap = _tmux.TmuxServerSnapshot(
                    clients=(
                        _tmux.TmuxClientInfo(
                            session_id="$1",
                            window_id="@1",
                            pane_id="%1",
                            client_tty="/dev/ttys012",
                            focused=True,
                            socket_path="/tmp/tmux-r3/default",
                        ),
                    ),
                    panes=(
                        _tmux.TmuxPaneInfo(
                            pane_id="%1",
                            session_id="$1",
                            window_id="@1",
                            pane_pid=70400,
                            pane_tty="/dev/ttys012",
                            socket_path="/tmp/tmux-r3/default",
                            current_path=str(proj),
                            pane_title="claude",
                        ),
                    ),
                )
                tracker = session_ctx.SessionTracker(
                    home_dir=home,
                    runtime_dir=rt_tmux,
                    proc_root=nonproc,
                    env={"HOME": str(home)},
                    tmux_probe_fn=lambda: snap,
                )
                tm_ps_seen: list[int] = []

                def _tm_ps(pid: int) -> tuple[str, int, str, list[str], bool]:
                    tm_ps_seen.append(pid)
                    return ("claude", 70400, "/dev/ttys012", ["claude"], True)

                with (
                    mock.patch.object(session_ctx._os_compat, "is_wsl_or_posix_host", return_value=True),
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(session_ctx, "_is_pid_alive", return_value=True),
                    mock.patch.object(tracker, "_find_tty_ssh_target", return_value=None),
                    mock.patch.object(session_registry, "ps_proc_info", side_effect=_tm_ps),
                    mock.patch.object(
                        session_ctx,
                        "_list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                ):
                    tm_hit = tracker.resolve_session(
                        window_title="claude",
                        window_cwd=str(proj),
                        window_tty="/dev/ttys012",
                    )
                self.assertIsNotNone(tm_hit)
                assert tm_hit is not None
                self.assertEqual((tm_hit.session_id, tm_hit.matched_by), (sid_tm, "tmux_registry"))
                self.assertEqual(tm_ps_seen, [70401])

    def test_windows_win32_transient_openprocess_and_partial_toolhelp_snapshot(self) -> None:
        """Win32 API-level fault injection for OpenProcess errors 8/1450 & partial Toolhelp snapshots."""
        import ctypes

        with mock.patch.object(_os_compat, "is_windows", return_value=True):
            # 1) OpenProcess transient resource errors (8, 1450) -> probe_pid_liveness == "error"
            #    -> probe_windows_cli_process == "indeterminate", verify_windows_cli_process == False!
            for open_seq in (
                [(0, 8)],
                [(0, 1450)],
                [(0, 5), (0, 1450)],
            ):
                last_err = [0]
                seq_it = iter(open_seq * 3)

                def _open_proc(_acc: int, _inh: int, _pid: int, it=seq_it, le=last_err) -> int:
                    h, err = next(it)
                    le[0] = err
                    return h

                api = _os_compat._Win32ProcessApi(
                    open_process=_open_proc,
                    get_exit_code_process=lambda _h, _p: 1,
                    wait_for_single_object=lambda _h, _ms: 0x00000102,
                    close_handle=lambda _h: 1,
                    get_last_error=lambda le=last_err: le[0],
                    set_last_error=lambda v, le=last_err: le.__setitem__(0, v),
                    c_uint32=ctypes.c_uint32,
                    byref=ctypes.byref,
                )
                with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                    self.assertEqual(_os_compat.probe_pid_liveness(5001), "error")
                    self.assertEqual(
                        _os_compat.probe_windows_cli_process(5001, "claude", expected_created_at=999),
                        "indeterminate",
                    )
                    self.assertFalse(
                        _os_compat.verify_windows_cli_process(5001, "claude", expected_created_at=999)
                    )

            # 2) GetExitCodeProcess transient error (1450) & WaitForSingleObject WAIT_FAILED -> "error"
            for exit_ok, exit_err, wait_rc in (
                (0, 1450, 0x00000102),
                (1, 0, 0xFFFFFFFF),
            ):
                last_err = [0]

                def _get_exit(_h: int, out_p: object, ok=exit_ok, err=exit_err, le=last_err) -> int:
                    le[0] = err
                    if ok:
                        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_uint32)).contents.value = 259
                    return ok

                api = _os_compat._Win32ProcessApi(
                    open_process=lambda _a, _i, _p: 123,
                    get_exit_code_process=_get_exit,
                    wait_for_single_object=lambda _h, _ms, wrc=wait_rc: wrc,
                    close_handle=lambda _h: 1,
                    get_last_error=lambda le=last_err: le[0],
                    set_last_error=lambda v, le=last_err: le.__setitem__(0, v),
                    c_uint32=ctypes.c_uint32,
                    byref=ctypes.byref,
                )
                with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                    self.assertEqual(_os_compat.probe_pid_liveness(5001), "error")

            # 3) Toolhelp _snapshot_windows_process_parents: mid-enumeration error (non-18)
            #    MUST discard the partial table and return {}, triggering "indeterminate" & fail-closed!
            def _make_snap_api(rows: list[tuple[int, int, str]], final_err: int, *, first_ok: bool = True):
                idx = [0]
                last_err = [0]
                closed: list[int] = []

                def _first(_snap: int, entry: object) -> int:
                    if not first_ok or not rows:
                        last_err[0] = final_err
                        return 0
                    pid, ppid, exe = rows[0]
                    entry.th32ProcessID = pid  # type: ignore[attr-defined]
                    entry.th32ParentProcessID = ppid  # type: ignore[attr-defined]
                    entry.szExeFile = exe  # type: ignore[attr-defined]
                    idx[0] = 1
                    return 1

                def _next(_snap: int, entry: object) -> int:
                    if idx[0] >= len(rows):
                        last_err[0] = final_err
                        return 0
                    pid, ppid, exe = rows[idx[0]]
                    entry.th32ProcessID = pid  # type: ignore[attr-defined]
                    entry.th32ParentProcessID = ppid  # type: ignore[attr-defined]
                    entry.szExeFile = exe  # type: ignore[attr-defined]
                    idx[0] += 1
                    return 1

                snap_api = _os_compat._Win32SnapshotApi(
                    create_toolhelp32_snapshot=lambda _f, _p: 777,
                    process32_first=_first,
                    process32_next=_next,
                    close_handle=lambda h: closed.append(h) or 1,
                    make_entry=lambda: SimpleNamespace(
                        th32ProcessID=0, th32ParentProcessID=0, szExeFile=""
                    ),
                    byref=lambda obj: obj,
                    get_last_error=lambda: last_err[0],
                    set_last_error=lambda v: last_err.__setitem__(0, v),
                    invalid_handle_value=-1,
                )
                return snap_api, closed

            # Mid-stream failure (err=8 != ERROR_NO_MORE_FILES 18) after collecting PID 1 -> discard partial dict!
            partial_api, closed_p = _make_snap_api([(1, 0, "System")], final_err=8)
            with (
                mock.patch.object(_os_compat, "_load_win32_snapshot_api", return_value=partial_api),
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=999),
            ):
                self.assertEqual(_os_compat._snapshot_windows_process_parents(), {})
                self.assertEqual(
                    _os_compat.probe_windows_cli_process(5001, "claude", expected_created_at=999),
                    "indeterminate",
                )
                self.assertFalse(
                    _os_compat.verify_windows_cli_process(5001, "claude", expected_created_at=999)
                )
            self.assertEqual(closed_p, [777, 777, 777])

            # Process32FirstW fails immediately -> {}
            first_fail_api, _ = _make_snap_api([], final_err=18, first_ok=False)
            with mock.patch.object(_os_compat, "_load_win32_snapshot_api", return_value=first_fail_api):
                self.assertEqual(_os_compat._snapshot_windows_process_parents(), {})

            # Clean termination with ERROR_NO_MORE_FILES (18) returns full table
            ok_api, _ = _make_snap_api([(1, 0, "System"), (5001, 1, "claude.exe")], final_err=18)
            with (
                mock.patch.object(_os_compat, "_load_win32_snapshot_api", return_value=ok_api),
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=999),
            ):
                self.assertEqual(
                    _os_compat._snapshot_windows_process_parents(),
                    {1: (0, "System"), 5001: (1, "claude.exe")},
                )
                self.assertEqual(
                    _os_compat.probe_windows_cli_process(5001, "claude", expected_created_at=999),
                    "alive",
                )
                self.assertTrue(
                    _os_compat.verify_windows_cli_process(5001, "claude", expected_created_at=999)
                )

    def test_session_title_short_cwd_and_conout_without_polluting_agy_stdout(self) -> None:
        self.assertEqual(session_title._short_cwd(r"C:\Users\Alice", r"C:\Users\Alice"), "~")
        self.assertEqual(session_title._short_cwd(r"c:\users\alice\repos\my-app", r"C:\Users\Alice"), "~/repos/my-app")
        self.assertEqual(session_title._short_cwd(r"C:\Users\Alice\a\b\my-app", r"C:\Users\Alice"), "~/…/my-app")
        self.assertEqual(session_title._short_cwd(r"C:\repos\my-app", r"C:\Users\Alice"), "…/my-app")
        self.assertEqual(session_title._short_cwd("C:\\", r"C:\Users\Alice"), "C:/")

        with tempfile.TemporaryDirectory(prefix="avi-m2b-hook-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            cid = "aaaa1111-2222-3333-4444-555566667777"
            pres = home / ".gemini" / "antigravity-cli" / "presence"
            pres.mkdir(parents=True)
            lock_f = pres / f"{cid}.lock"
            lock_f.write_text("", encoding="utf-8")
            _write_agy_transcript(home, cid, r"C:\repos\中文项目")

            osc_payloads: list[str] = []
            stdout_raw = io.BytesIO()
            stdout_wrapper = SimpleNamespace(buffer=stdout_raw, write=lambda s: None, flush=lambda: None)
            stdin_payload = json.dumps(
                {"conversationId": cid, "cwd": r"C:\repos\中文项目"}, ensure_ascii=False
            ).encode("utf-8")
            stdin_wrapper = SimpleNamespace(buffer=io.BytesIO(stdin_payload))
            env = {
                "USERPROFILE": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }

            def _fake_get_mode(_h: int, out_ptr: object) -> int:
                ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = 0x0004
                return 1

            def _fake_write_console(_h: int, text: str, length: int, out_ptr: object, _res: object) -> int:
                osc_payloads.append(text)
                ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = length
                return 1

            fake_console_api = _os_compat._Win32ConsoleApi(
                create_file=lambda *args: 55,
                get_console_mode=_fake_get_mode,
                write_console=_fake_write_console,
                close_handle=lambda _h: 1,
                c_uint32=ctypes.c_uint32,
                byref=ctypes.byref,
                invalid_handle_value=-1,
            )
            cur_pid = os.getpid()
            fake_proc_table = {
                cur_pid: (8800, "python.exe"),
                8800: (7788, "powershell.exe"),
                7788: (100, "agy.exe"),
            }

            held_lock = _zerokit_file_lock.acquire(lock_f, blocking=False, shared=False)
            try:
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    mock.patch.object(_os_compat, "harden_private_acl"),
                    mock.patch.object(
                        _os_compat,
                        "_win32_create_private_file_fd",
                        side_effect=_mock_win32_create_private_file_fd(),
                    ),
                    mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=778800001),
                    mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=fake_proc_table),
                    mock.patch.object(_os_compat, "read_windows_process_cmdline", return_value=["agy.exe"]),
                    mock.patch.object(_os_compat, "_load_win32_console_api", return_value=fake_console_api),
                    mock.patch.object(
                        session_discovery,
                        "ps_proc_info_with_start",
                        side_effect=AssertionError("must not invoke ps on Windows"),
                    ),
                    mock.patch.object(
                        session_discovery,
                        "is_agy_presence_lock_held_nonproc",
                        side_effect=AssertionError("must not invoke fcntl flock on Windows"),
                    ),
                    mock.patch.object(sys, "stdin", stdin_wrapper),
                    mock.patch.object(sys, "stdout", stdout_wrapper),
                ):
                    rc = session_title.run_session_hook("agy", env=env)
            finally:
                held_lock.release()

            self.assertEqual(rc, 0)
            # P1-5 hard contract: raw stdout bytes MUST be exact b"{}\n" (LF-only, no CRLF, zero OSC 2 bytes)
            self.assertEqual(stdout_raw.getvalue(), b"{}\n")
            self.assertEqual(len(osc_payloads), 1)
            self.assertTrue(osc_payloads[0].startswith("\x1b]2;"))
            self.assertTrue(osc_payloads[0].endswith("\x07"))
            self.assertIn("[#aaaa1111]", osc_payloads[0])
            self.assertIn("中文项目", osc_payloads[0])

            # Registry recorded real agent_pid=7788, pid_created_at, and lossless UTF-8 cwd
            reg_path = rt / "sessions" / "agy-aaaa1111.json"
            self.assertTrue(reg_path.is_file())
            saved = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["agent_pid"], 7788)
            self.assertEqual(saved["pid_created_at"], 778800001)
            self.assertEqual(saved["cwd"], "C:/repos/中文项目")

            # P0-1: Claude under node.exe wrapper on Windows is identified after stripping .exe,
            # while missing ancestor PID fails closed without writing registry or OSC 2!
            cl_sid = "bbbb2222-3333-4444-5555-666677778888"
            cl_tp = home / ".claude" / "projects" / "proj" / f"{cl_sid}.jsonl"
            _write_claude_jsonl(cl_tp, cl_sid, r"C:\repos\demo")
            node_table = {
                cur_pid: (9100, "python.exe"),
                9100: (9200, "powershell.exe"),
                9200: (100, "node.exe"),
            }
            osc_payloads.clear()
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=920000001),
                mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=node_table),
                mock.patch.object(
                    _os_compat,
                    "read_windows_process_cmdline",
                    return_value=[r"C:\Program Files\nodejs\node.exe", r"C:\Users\u\AppData\Roaming\npm\node_modules\@anthropic-ai\claude-code\cli.js"],
                ),
                mock.patch.object(_os_compat, "_load_win32_console_api", return_value=fake_console_api),
            ):
                ok_cl = session_title.update_claude_session(
                    {"session_id": cl_sid, "transcript_path": str(cl_tp), "cwd": r"C:\repos\demo"},
                    home=home,
                    runtime_dir=rt,
                    start_pid=cur_pid,
                    env=env,
                )
            self.assertTrue(ok_cl)
            self.assertEqual(len(osc_payloads), 1)
            cl_reg = json.loads((rt / "sessions" / "claude-bbbb2222.json").read_text(encoding="utf-8"))
            self.assertEqual(cl_reg["agent_pid"], 9200)
            self.assertEqual(cl_reg["pid_created_at"], 920000001)

            # Missing ancestor -> fail closed (False, no registry file, no OSC 2)
            osc_payloads.clear()
            cl_sid_missing = "cccc3333-4444-5555-6666-777788889999"
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value={cur_pid: (100, "python.exe")}),
                mock.patch.object(_os_compat, "_load_win32_console_api", return_value=fake_console_api),
            ):
                ok_missing = session_title.update_claude_session(
                    {"session_id": cl_sid_missing, "transcript_path": str(cl_tp), "cwd": r"C:\repos\demo"},
                    home=home,
                    runtime_dir=rt,
                    start_pid=cur_pid,
                    env=env,
                )
            self.assertFalse(ok_missing)
            self.assertEqual(osc_payloads, [])
            self.assertFalse((rt / "sessions" / "claude-cccc3333.json").exists())


class TestWindowsSessionCtxRoutingAndIsolation(unittest.TestCase):
    """Tests for native Windows terminal session routing, Layer 0 shell cwd, and fail-closed guarantees."""

    def test_native_windows_tier1_registry_stale_exited_and_zero_conpty_scan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-ctx-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            repo = home / "repos" / "my-app"
            repo.mkdir(parents=True)
            nonproc = root / "no-proc"

            cl_sid = "12345678-aaaa-bbbb-cccc-111122223333"
            cl_tp = home / ".claude" / "projects" / "proj" / f"{cl_sid}.jsonl"
            _write_claude_jsonl(cl_tp, cl_sid, str(repo))

            agy_cid = "87654321-aaaa-bbbb-cccc-444455556666"
            (home / ".gemini" / "antigravity-cli" / "presence").mkdir(parents=True)
            agy_lock_path = home / ".gemini" / "antigravity-cli" / "presence" / f"{agy_cid}.lock"
            agy_lock_path.write_text("", encoding="utf-8")
            _write_agy_transcript(home, agy_cid, str(repo))

            codex_sid = "abcdef12-3456-7890-abcd-ef1234567890"
            codex_tp = home / ".codex" / "sessions" / "2026" / "12" / "18" / f"rollout-2026-{codex_sid}.jsonl"
            _write_codex_rollout(codex_tp, codex_sid, str(repo))

            # P1-8: Mismatched Codex rollout (filename has UUID A, session_meta.id has UUID B)
            fake_uuid_a = "fedcba98-7654-3210-fedc-ba9876543210"
            fake_uuid_b = "00001111-2222-3333-4444-555566667777"
            bad_codex_tp = home / ".codex" / "sessions" / "2026" / "12" / "18" / f"rollout-2026-{fake_uuid_a}.jsonl"
            _write_codex_rollout(bad_codex_tp, fake_uuid_b, str(repo))

            # P1-2: Even when a fake /proc directory exists AND a tmux override is configured,
            # native Windows MUST never touch /proc, tmux, or fallback scanner!
            fake_proc_dir = root / "proc"
            fake_proc_dir.mkdir()

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=55550001),
            ):
                session_registry.write_session_registry_entry(
                    rt, cli="claude", session_id=cl_sid, jsonl_path=str(cl_tp), cwd=str(repo), agent_pid=6001
                )
                session_registry.write_session_registry_entry(
                    rt, cli="agy", session_id=agy_cid, jsonl_path="", cwd=str(repo), agent_pid=6002
                )

                tracker = session_ctx.SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=fake_proc_dir,
                    tmux_probe_fn=lambda: (_ for _ in ()).throw(AssertionError("must not call tmux on Windows")),
                    env=_make_win_env(home),
                )

                with mock.patch.object(
                    session_ctx,
                    "_scan_nonproc_fallback_sessions",
                    side_effect=AssertionError("native Windows must never call fallback scanner"),
                ):
                    # 1. Live registered Claude session matches O(1)
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                        mock.patch.object(
                            _os_compat,
                            "_snapshot_windows_process_parents",
                            return_value={6001: (1, "claude.exe"), 6002: (1, "agy.exe")},
                        ),
                    ):
                        m_cl = tracker.resolve_session("claude · ~/repos/my-app [#12345678]", window_process="WindowsTerminal.exe")
                    self.assertIsNotNone(m_cl)
                    assert m_cl is not None
                    self.assertEqual(m_cl.cli, "claude")
                    self.assertEqual(m_cl.session_id, cl_sid)
                    self.assertFalse(tracker.last_sync_remote_vetoed)

                    # P0-2: PowerShell directory name containing live [#12345678] or Codex UUID
                    # MUST NEVER hijack Claude or Codex sessions!
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                        mock.patch.object(
                            _os_compat,
                            "_snapshot_windows_process_parents",
                            return_value={6001: (1, "claude.exe")},
                        ),
                    ):
                        for forged_title in (
                            "pwsh | C:/work/[#12345678]",
                            f"pwsh | ~/work/{codex_sid}",
                            r"PS C:\work\[#12345678]",
                            "[1/2] Administrator: pwsh | C:/work/[claude:#12345678]",
                            "pwsh | C:/work/[@prodbox]",
                        ):
                            self.assertIsNone(parse_window_title_hint(forged_title), msg=forged_title)
                            self.assertIsNone(
                                tracker.resolve_session(forged_title, window_process="WindowsTerminal.exe"),
                                msg=forged_title,
                            )
                            self.assertFalse(tracker.last_sync_remote_vetoed, msg=forged_title)

                    # 2. Exited Claude agent_pid -> immediate stale_exited fail-closed (None)
                    with mock.patch.object(_os_compat, "probe_pid_liveness", return_value="gone"):
                        m_cl_dead = tracker.resolve_session("claude · ~/repos/my-app [#12345678]", window_process="WindowsTerminal.exe")
                    self.assertIsNone(m_cl_dead)
                    self.assertFalse(tracker.last_sync_remote_vetoed)

                    # 3. Live registered AGY session matches ONLY when presence lock is truly held
                    agy_held = _zerokit_file_lock.acquire(agy_lock_path, blocking=False, shared=False)
                    try:
                        with (
                            mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                            mock.patch.object(
                                _os_compat,
                                "_snapshot_windows_process_parents",
                                return_value={6002: (1, "agy.exe")},
                            ),
                        ):
                            m_agy = tracker.resolve_session("agy · ~/repos/my-app [#87654321]", window_process="WindowsTerminal.exe")
                    finally:
                        agy_held.release()
                    self.assertIsNotNone(m_agy)
                    assert m_agy is not None
                    self.assertEqual(m_agy.cli, "agy")
                    self.assertEqual(m_agy.session_id, agy_cid)

                    # 4. Exited AGY agent_pid or released lock -> immediate fail-closed
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                        mock.patch.object(
                            _os_compat,
                            "_snapshot_windows_process_parents",
                            return_value={6002: (1, "agy.exe")},
                        ),
                    ):
                        m_agy_unheld = tracker.resolve_session("agy · ~/repos/my-app [#87654321]", window_process="WindowsTerminal.exe")
                    self.assertIsNone(m_agy_unheld)

                    # 5. Unregistered Codex full 36-char thread-id UUID matches rollout ONLY when session_meta.id matches
                    m_cx = tracker.resolve_session(f"codex · my-app {codex_sid}", window_process="WindowsTerminal.exe")
                    self.assertIsNotNone(m_cx)
                    assert m_cx is not None
                    self.assertEqual(m_cx.cli, "codex")
                    self.assertEqual(m_cx.session_id, codex_sid)

                    # P1-8: Mismatched session_meta.id rejected; Claude/AGY title with Codex UUID does NOT hit Codex!
                    self.assertIsNone(
                        tracker.resolve_session(f"codex · my-app {fake_uuid_a}", window_process="WindowsTerminal.exe")
                    )
                    self.assertIsNone(
                        tracker.resolve_session(f"claude · my-app {codex_sid}", window_process="WindowsTerminal.exe")
                    )
                    self.assertIsNone(
                        tracker.resolve_session(f"agy · my-app {codex_sid}", window_process="WindowsTerminal.exe")
                    )

                    # 6. No title fingerprint -> fail-closed None (never guesses from disk/ConPTY),
                    #    and exposes verified local shell cwd for Layer 0 without remote veto!
                    m_shell = tracker.resolve_session("pwsh | ~/repos/my-app", window_process="WindowsTerminal.exe")
                    self.assertIsNone(m_shell)
                    self.assertFalse(tracker.last_sync_remote_vetoed)
                    self.assertEqual(
                        Path(tracker.last_route_evidence.resolved_cwd).resolve(),
                        repo.resolve(),
                    )

                    # P1-7 / P1-D: Layer 0 checks ancestors strictly TOP-DOWN so `junc/sub` is NEVER lstat'd!
                    junc_sub = repo / "junc" / "sub"
                    junc_sub.mkdir(parents=True)
                    real_lstat = os.lstat
                    lstat_order: list[str] = []

                    def _fake_junc_lstat(p: object) -> object:
                        p_norm = str(p).replace("\\", "/")
                        lstat_order.append(p_norm)
                        if p_norm.endswith("/junc"):
                            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_reparse_tag=0xA0000003)
                        return real_lstat(p)  # type: ignore[arg-type]

                    with (
                        mock.patch.object(_os_compat.os, "lstat", side_effect=_fake_junc_lstat),
                        mock.patch.object(
                            _os_compat.os.path,
                            "realpath",
                            side_effect=AssertionError("must reject junction before realpath"),
                        ),
                    ):
                        self.assertIsNone(
                            tracker.resolve_session("pwsh | ~/repos/my-app/junc/sub", window_process="WindowsTerminal.exe")
                        )
                        self.assertEqual(tracker.last_route_evidence.resolved_cwd, "")
                    self.assertTrue(any(p.endswith("/junc") for p in lstat_order))
                    self.assertFalse(
                        any(p.endswith("/junc/sub") for p in lstat_order),
                        msg=f"must inspect ancestors top-down before descendant: {lstat_order}",
                    )

                    # 7. Native PowerShell `PS C:\repos\app` MUST NOT set remote_vetoed on native Windows
                    m_ps = tracker.resolve_session(r"PS C:\repos\app", window_process="powershell.exe")
                    self.assertIsNone(m_ps)
                    self.assertFalse(tracker.last_sync_remote_vetoed)

                    # 8. Remote SSH & UNC titles (including P1-3 tab/elevation prefixes & mixed slashes) MUST set remote_vetoed = True
                    for rem_title, rem_proc in (
                        ("dev@prodbox: ~/app", "WindowsTerminal.exe"),
                        ("claude · app [#12345678] [@prodbox]", "WindowsTerminal.exe"),
                        (r"PS \\fileserver\share\repo", "powershell.exe"),
                        (r"\\fileserver\share\repo", "cmd.exe"),
                        (r"[1/2] PS \\srv\repo [#12345678]", "WindowsTerminal.exe"),
                        (r"PS /\srv\repo [#12345678]", "powershell.exe"),
                        (r"PS \/srv\repo [#12345678]", "powershell.exe"),
                        ("管理员: ssh user@prodbox [#12345678]", "WindowsTerminal.exe"),
                        ("[1/2] 管理员: ssh user@prodbox [#12345678]", "WindowsTerminal.exe"),
                        ("prodbox - PuTTY", "putty.exe"),
                    ):
                        m_rem = tracker.resolve_session(rem_title, window_process=rem_proc)
                        self.assertIsNone(m_rem, msg=rem_title)
                        self.assertTrue(tracker.last_sync_remote_vetoed, msg=f"expected remote_vetoed for {rem_title}")

    def test_wsl2_posix_still_vetoes_native_windows_powershell_titles(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-wsl-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            repo = home / "repos" / "my-app"
            repo.mkdir(parents=True)
            cl_sid = "12345678-aaaa-bbbb-cccc-111122223333"
            cl_tp = home / ".claude" / "projects" / "proj" / f"{cl_sid}.jsonl"
            _write_claude_jsonl(cl_tp, cl_sid, str(repo))
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=False),
                mock.patch.object(_os_compat, "current_posix_uid", return_value=1000),
            ):
                tracker = session_ctx.SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=root / "no-proc",
                    env={"HOME": str(home), "WSL_DISTRO_NAME": "Ubuntu"},
                )
                # P0-2: WSL2 must veto BOTH traditional `PS C:\...` AND new `pwsh | ...` titles
                # even when a background WSL session with matching basename exists!
                for win_title, proc in (
                    (r"PS C:\repos\my-app", "powershell.exe"),
                    ("pwsh | ~/repos/my-app", "WindowsTerminal.exe"),
                    ("pwsh | C:/repos/my-app", "WindowsTerminal.exe"),
                    ("[1/2] Administrator: pwsh | ~/repos/my-app", "WindowsTerminal.exe"),
                ):
                    self.assertIsNone(tracker.resolve_session(win_title, window_process=proc), msg=win_title)
                    self.assertTrue(tracker.last_sync_remote_vetoed, msg=f"expected WSL2 veto for {win_title}")

    def test_extract_local_prompt_cwd_windows_shell_and_guards(self) -> None:
        self.assertIsNone(remote_foreground.extract_local_prompt_cwd(r"PS C:\repos\app", (), allow_windows_shell=False))
        self.assertEqual(
            remote_foreground.extract_local_prompt_cwd(r"PS C:\repos\app", (), allow_windows_shell=True),
            r"C:\repos\app",
        )
        self.assertEqual(
            remote_foreground.extract_local_prompt_cwd(r"Administrator: PS C:\repos\app>", (), allow_windows_shell=True),
            r"C:\repos\app",
        )
        self.assertEqual(
            remote_foreground.extract_local_prompt_cwd("pwsh | ~/repos/app", (), allow_windows_shell=True),
            "~/repos/app",
        )
        # Truncated ellipsis or UNC must return None
        self.assertIsNone(remote_foreground.extract_local_prompt_cwd("pwsh | .../my-app", (), allow_windows_shell=True))
        self.assertIsNone(remote_foreground.extract_local_prompt_cwd(r"pwsh | \\srv\share", (), allow_windows_shell=True))


class TestWindowsPowerShellAndIntegrate(unittest.TestCase):
    """Tests for voice-prompt.ps1 ASCII/PS5.1 syntax and integrate.py Windows $PROFILE & hooks."""

    def test_powershell_scripts_are_pure_7bit_ascii_no_bom_and_ps51_compatible(self) -> None:
        for fname in ("voice-prompt.ps1", "session-hook.ps1"):
            ps1_path = REPO_ROOT / "integrations" / "powershell" / fname
            self.assertTrue(ps1_path.is_file(), msg=fname)
            raw = ps1_path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fname}")
            self.assertTrue(all(b <= 0x7F for b in raw), f"Non-ASCII bytes forbidden in {fname}")
            text = raw.decode("ascii")
            # Must NOT use PowerShell 7-only operators/escapes
            self.assertNotIn("`e", text, msg=fname)
            self.assertNotIn("??", text, msg=fname)
            self.assertNotIn("&&", text, msg=fname)
            self.assertNotIn("||", text, msg=fname)

        prompt_text = (REPO_ROOT / "integrations" / "powershell" / "voice-prompt.ps1").read_text(encoding="ascii")
        # Must include managed markers, StrictMode-safe reload guard, C1 filter, and PS 5.1 ESC/BEL
        self.assertIn(integrate_mod.PS_PROFILE_BEGIN_MARKER, prompt_text)
        self.assertIn(integrate_mod.PS_PROFILE_END_MARKER, prompt_text)
        self.assertIn("Get-Variable -Scope Global -Name __AviOrigPromptFn", prompt_text)
        self.assertIn(r"[\x00-\x1f\x7f-\x9f]", prompt_text)
        self.assertIn("[char]27", prompt_text)
        self.assertIn("[char]7", prompt_text)
        # Embedded block must match standalone voice-prompt.ps1 block
        b_start = prompt_text.index(integrate_mod.PS_PROFILE_BEGIN_MARKER)
        self.assertEqual(prompt_text[b_start:].strip(), integrate_mod.PS_PROFILE_MANAGED_BLOCK.strip())

        hook_text = (REPO_ROOT / "integrations" / "powershell" / "session-hook.ps1").read_text(encoding="ascii")
        self.assertEqual(hook_text, integrate_mod.WINDOWS_SESSION_HOOK_SCRIPT)
        self.assertIn("-I -X utf8 -m agent_voice_input._entry", hook_text)
        self.assertNotIn("-m agent_voice_input ", hook_text)
        self.assertIn("0x7B, 0x7D, 0x0A", hook_text)
        self.assertIn("OpenStandardInput", hook_text)
        self.assertIn("OpenStandardOutput", hook_text)

        blk_bytes = integrate_mod.PS_PROFILE_MANAGED_BLOCK.encode("utf-8")
        self.assertTrue(all(b <= 0x7F for b in blk_bytes))
        self.assertTrue(all(b <= 0x7F for b in integrate_mod.WINDOWS_SESSION_HOOK_SCRIPT.encode("utf-8")))

    def test_powershell_dual_profile_install_idempotent_encoding_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-psprof-") as td:
            root = Path(td)
            home = root / "home"
            cache = root / "cache"
            ps5 = home / "Documents" / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1"
            ps7 = home / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1"
            ps5.parent.mkdir(parents=True)
            ps7.parent.mkdir(parents=True)

            # PS 5.1 profile with UTF-16 LE BOM + custom prompt; PS 7 profile with UTF-8 + custom alias
            orig_ps5_text = "function prompt { 'CUSTOM> ' }\r\n"
            ps5.write_bytes(b"\xff\xfe" + orig_ps5_text.encode("utf-16-le"))
            orig_ps7_text = "Set-Alias g git\n"
            ps7.write_text(orig_ps7_text, encoding="utf-8")

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(
                    _os_compat.os, "fchmod", side_effect=AssertionError("no fchmod on Windows"), create=True
                ),
            ):
                # Status before install
                st_before = {
                    s.cli: s
                    for s in integrate_mod.inspect_integrations(
                        home_dir=home, platform="windows", which_fn=lambda _: None
                    )
                }
                self.assertIn("powershell", st_before)
                self.assertTrue(st_before["powershell"].installed)
                self.assertFalse(st_before["powershell"].configured)

                # Dry-run does not modify files
                dry = integrate_mod.apply_integrations(
                    "powershell", dry_run=True, home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                )
                self.assertEqual(dry[0].action, "would_install")
                self.assertEqual(ps5.read_bytes(), b"\xff\xfe" + orig_ps5_text.encode("utf-16-le"))

                # Real install updates both PS 5.1 and PS 7 profiles while preserving UTF-16 LE BOM
                res = integrate_mod.apply_integrations(
                    "powershell", home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                )
                self.assertEqual(res[0].action, "installed")
                self.assertIn("ps5.1", res[0].detail)
                self.assertIn("ps7", res[0].detail)

                ps5_bytes = ps5.read_bytes()
                self.assertTrue(ps5_bytes.startswith(b"\xff\xfe"), "must preserve UTF-16 LE BOM")
                ps5_decoded = ps5_bytes[2:].decode("utf-16-le")
                self.assertIn("function prompt { 'CUSTOM> ' }", ps5_decoded)
                self.assertIn(integrate_mod.PS_PROFILE_BEGIN_MARKER, ps5_decoded)
                self.assertIn(integrate_mod.PS_PROFILE_END_MARKER, ps5_decoded)

                ps7_decoded = ps7.read_text(encoding="utf-8")
                self.assertIn("Set-Alias g git", ps7_decoded)
                self.assertIn(integrate_mod.PS_PROFILE_BEGIN_MARKER, ps7_decoded)

                # Idempotent second install -> already_configured
                res2 = integrate_mod.apply_integrations(
                    "powershell", home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                )
                self.assertEqual(res2[0].action, "already_configured")

                # Status after install + doctor summary
                st_after = {
                    s.cli: s
                    for s in integrate_mod.inspect_integrations(
                        home_dir=home, platform="windows", which_fn=lambda _: None
                    )
                }
                self.assertTrue(st_after["powershell"].configured)
                self.assertIn("ps5.1", st_after["powershell"].detected_via)
                self.assertIn("ps7", st_after["powershell"].detected_via)

                doc_summary = cli_doctor._inspect_hook_summary(
                    {"USERPROFILE": str(home)}, root / "rt", platform_kind="windows"
                )
                self.assertIn("powershell", doc_summary)

                # Uninstall cleanly removes only the managed block and keeps UTF-16 LE BOM + user lines
                un = integrate_mod.apply_integrations(
                    "powershell", uninstall=True, home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                )
                self.assertEqual(un[0].action, "uninstalled")
                ps5_after = ps5.read_bytes()
                self.assertTrue(ps5_after.startswith(b"\xff\xfe"))
                self.assertEqual(ps5_after[2:].decode("utf-16-le"), orig_ps5_text)
                self.assertEqual(ps7.read_text(encoding="utf-8"), orig_ps7_text)

                # Second uninstall -> not_configured
                un2 = integrate_mod.apply_integrations(
                    "powershell", uninstall=True, home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                )
                self.assertEqual(un2[0].action, "not_configured")

    def test_powershell_profile_rejects_reparse_point_unc_and_malformed_markers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-psbad-") as td:
            root = Path(td)
            home = root / "home"
            cache = root / "cache"
            ps7 = home / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1"
            ps7.parent.mkdir(parents=True)
            ps7.write_text(f"{integrate_mod.PS_PROFILE_BEGIN_MARKER}\n# missing end marker\n", encoding="utf-8")

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
            ):
                # Malformed single-sided marker fails closed
                bad_mark = integrate_mod.apply_integrations(
                    "powershell", home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                )
                self.assertEqual(bad_mark[0].action, "error")
                self.assertIn("malformed", bad_mark[0].detail)

                # Reparse point on profile file rejected
                ps7.write_text("Write-Host ok\n", encoding="utf-8")
                real_lstat = os.lstat

                def _fake_lstat(p: object) -> object:
                    if str(p) == str(ps7):
                        return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_reparse_tag=0xA000000C)
                    return real_lstat(p)  # type: ignore[arg-type]

                with mock.patch.object(integrate_mod.os, "lstat", side_effect=_fake_lstat):
                    bad_rep = integrate_mod.apply_integrations(
                        "powershell", home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                    )
                self.assertEqual(bad_rep[0].action, "error")
                self.assertIn("symlink/reparse", bad_rep[0].detail)

                # UNC target path rejected
                unc_err = integrate_mod._check_safe_ps_profile_ancestors(
                    Path(r"\\server\share\PowerShell\profile.ps1"), home
                )
                self.assertIn("UNC", unc_err)

    def test_windows_claude_and_agy_hooks_and_cli_common_tip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-winhooks-") as td:
            root = Path(td)
            home = root / "home"
            cache = root / "cache"
            (home / ".claude").mkdir(parents=True)
            (home / ".gemini" / "config").mkdir(parents=True)

            hook_win32_created: list[Path] = []
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl") as m_harden,
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(hook_win32_created),
                ),
            ):
                # Tip lines include powershell & detected CLIs with Windows-accurate single/multi-window wording
                tip = cli_common._format_integrate_tip_lines(
                    {"USERPROFILE": str(home)}, home_dir=home, platform_name="windows", which_fn=lambda _: None
                )
                self.assertTrue(tip)
                self.assertIn("claude", tip[0])
                self.assertIn("powershell", tip[0])
                self.assertIn("single- and multi-window", tip[1])

                acts = {
                    a.cli: a
                    for a in integrate_mod.apply_integrations(
                        "all", home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                    )
                }
                self.assertEqual(acts["claude"].action, "installed")
                self.assertEqual(acts["agy"].action, "installed")
                self.assertEqual(acts["powershell"].action, "installed")
                self.assertEqual(acts["codex"].action, "not_installed")

                managed_script = home / ".agent-voice-input" / "hooks" / "session-hook.ps1"
                self.assertTrue(managed_script.is_file())
                self.assertEqual(managed_script.read_text(encoding="ascii"), integrate_mod.WINDOWS_SESSION_HOOK_SCRIPT)

                claude_cfg = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
                cl_cmd = claude_cfg["hooks"]["SessionStart"][0]["hooks"][0]["command"]
                # P0-3 & P0-4: zero `$` in command string, invokes managed -File script, no `-m agent_voice_input`
                self.assertNotIn("$", cl_cmd)
                self.assertNotIn("sh -c", cl_cmd)
                self.assertIn("-InputFormat None", cl_cmd)
                self.assertIn("-File", cl_cmd)
                self.assertIn("session-hook.ps1", cl_cmd)
                self.assertIn("-Mode claude", cl_cmd)

                agy_cfg = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
                ag_cmd = agy_cfg[integrate_mod.AGY_NAMESPACE_KEY]["SessionStart"][0]["command"]
                self.assertNotIn("$", ag_cmd)
                self.assertNotIn("sh -c", ag_cmd)
                self.assertIn("-InputFormat None", ag_cmd)
                self.assertIn("-File", ag_cmd)
                self.assertIn("session-hook.ps1", ag_cmd)
                self.assertIn("-Mode agy", ag_cmd)

                # Legacy Windows managed hook commands without `-InputFormat None` remain recognized,
                # upgraded in-place on install, and cleanly removed on uninstall.
                old_cl_cmd = cl_cmd.replace(" -InputFormat None", "")
                old_ag_cmd = ag_cmd.replace(" -InputFormat None", "")
                self.assertNotEqual(old_cl_cmd, cl_cmd)
                self.assertTrue(
                    integrate_mod._is_managed_windows_hook_file_cmd(old_cl_cmd, managed_script_path=managed_script)
                )
                self.assertTrue(
                    integrate_mod._is_managed_windows_hook_file_cmd(old_ag_cmd, managed_script_path=managed_script)
                )
                self.assertTrue(
                    integrate_mod._should_upgrade_managed_cmd(
                        old_cl_cmd,
                        integrate_mod._LEGACY_CLAUDE_HOOK_COMMANDS,
                        cl_cmd,
                        managed_script_path=managed_script,
                    )
                )
                self.assertTrue(
                    integrate_mod._should_upgrade_managed_cmd(
                        old_ag_cmd,
                        integrate_mod._LEGACY_AGY_HOOK_COMMANDS,
                        ag_cmd,
                        managed_script_path=managed_script,
                    )
                )

                # Clean uninstall removes managed Windows hooks AND cleans up unused session-hook.ps1
                un = {
                    a.cli: a
                    for a in integrate_mod.apply_integrations(
                        ["claude", "agy"],
                        uninstall=True,
                        home_dir=home,
                        cache_dir=cache,
                        platform="windows",
                        which_fn=lambda _: None,
                    )
                }
                self.assertEqual(un["claude"].action, "uninstalled")
                self.assertEqual(un["agy"].action, "uninstalled")
                self.assertEqual(json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8")), {})
                self.assertEqual(json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8")), {})
                self.assertFalse(managed_script.exists())

                # P1-9: Legacy top-level AGY SessionStart upgraded on Windows MUST be cleanly removable on uninstall
                hooks_path = home / ".gemini" / "config" / "hooks.json"
                hooks_path.write_text(
                    json.dumps(
                        {
                            "SessionStart": [{"type": "command", "command": integrate_mod.AGY_HOOK_COMMAND, "timeout": 5}],
                            "custom-other": {"SessionStart": [{"type": "command", "command": "echo keep"}]},
                        }
                    ),
                    encoding="utf-8",
                )
                up_agy = integrate_mod.apply_integrations(
                    "agy", home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                )
                self.assertEqual(up_agy[0].action, "installed")
                upgraded = json.loads(hooks_path.read_text(encoding="utf-8"))
                self.assertIn("session-hook.ps1", upgraded["SessionStart"][0]["command"])
                self.assertTrue(managed_script.is_file())
                # Existing file write on Windows used creation-time private DACL even when st_mode != 0o600
                self.assertTrue(m_harden.called)
                self.assertTrue(
                    any(
                        p.parent == hooks_path.parent
                        and p.name.startswith(f".{hooks_path.name}.")
                        and p.name.endswith(".tmp")
                        for p in hook_win32_created
                    )
                )

                un_legacy = integrate_mod.apply_integrations(
                    "agy", uninstall=True, home_dir=home, cache_dir=cache, platform="windows", which_fn=lambda _: None
                )
                self.assertEqual(un_legacy[0].action, "uninstalled")
                after_legacy_un = json.loads(hooks_path.read_text(encoding="utf-8"))
                self.assertNotIn("SessionStart", after_legacy_un)
                self.assertEqual(
                    after_legacy_un["custom-other"]["SessionStart"][0]["command"],
                    "echo keep",
                )
                self.assertFalse(managed_script.exists())

    def test_p2_profile_verbatim_roundtrip_partial_status_cache_dir_and_backup_error(self) -> None:
        # P2: Mixed newlines & trailing blank lines outside managed block survive install + uninstall verbatim
        mixed_orig = "Set-Alias g git\r\nWrite-Host 'hi'\n\n"
        installed_txt, ch1, err1 = integrate_mod._patch_ps_profile_text(mixed_orig, uninstall=False)
        self.assertEqual(err1, "")
        self.assertTrue(ch1)
        assert installed_txt is not None
        self.assertTrue(installed_txt.startswith(mixed_orig))
        uninstalled_txt, ch2, err2 = integrate_mod._patch_ps_profile_text(installed_txt, uninstall=True)
        self.assertEqual(err2, "")
        self.assertTrue(ch2)
        self.assertEqual(uninstalled_txt, mixed_orig)

        # P2: Cache dir on Windows ignores XDG_CACHE_HOME (aligned with _os_compat.default_cache_dir)
        with tempfile.TemporaryDirectory(prefix="avi-m2b-p2-") as td:
            root = Path(td)
            home = root / "home"
            local_ad = root / "LocalAppData"
            ps5 = home / "Documents" / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1"
            ps5.parent.mkdir(parents=True)
            ps5.write_text(integrate_mod.PS_PROFILE_MANAGED_BLOCK + "\r\n", encoding="utf-8")

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
            ):
                resolved_cache = integrate_mod._resolve_cache_dir(
                    None,
                    home,
                    {
                        "USERPROFILE": str(home),
                        "LOCALAPPDATA": str(local_ad),
                        "XDG_CACHE_HOME": str(root / "xdg_ignored"),
                    },
                )
                self.assertEqual(resolved_cache, local_ad / "agent-voice-input" / "cache")

                # P2: Partial PS 5.1-only config reports configured=False + partial status in text & doctor
                st_partial = integrate_mod.inspect_integrations(
                    home_dir=home, platform="windows", targets=("powershell",), which_fn=lambda _: None
                )[0]
                self.assertFalse(st_partial.configured)
                self.assertIn("partial: missing ps7", st_partial.detected_via)
                txt_status = integrate_mod.format_status_text([st_partial])
                self.assertIn("partially configured", txt_status)

                doc_partial = cli_doctor._inspect_hook_summary(
                    {"USERPROFILE": str(home)}, root / "rt", platform_kind="windows"
                )
                self.assertIn("powershell (partial:", doc_partial)

                # P2: ConfigError from backup ensure_secure_dir is caught into structured IntegrationAction(error)
                with mock.patch.object(
                    integrate_mod, "ensure_secure_dir", side_effect=ConfigError("unsafe backup dir")
                ):
                    err_res = integrate_mod.apply_integrations(
                        "powershell",
                        uninstall=True,
                        home_dir=home,
                        cache_dir=root / "cache",
                        platform="windows",
                        which_fn=lambda _: None,
                    )
                self.assertEqual(err_res[0].action, "error")
                self.assertIn("unsafe backup dir", err_res[0].detail)


class TestWindowsM2BR2Fixes(unittest.TestCase):
    """Focused regression tests for all M2-B R2 P0, P1, and P2 fixes."""

    def test_p0a_win_shim_get_title_session_token_blocks_explicit_windows_shell_titles(self) -> None:
        ps1_text = (REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1").read_text(encoding="ascii")
        # Extract Get-TitleSessionToken body and verify exact parity on explicit Windows shell titles
        fn_start = ps1_text.index("function Get-TitleSessionToken([string]$title) {")
        fn_end = ps1_text.index("\ntry {", fn_start)
        fn_body = ps1_text[fn_start:fn_end]
        # Verify ASCII-only Unicode escapes for elevation & middle-dot are present in win_shim.ps1
        self.assertIn(r"\u7ba1\u7406\u5458:", fn_body)
        self.assertIn(r"[\u00b7|]", fn_body)
        self.assertIn(r"[A-Za-z]:[/\\]", fn_body)

        # Simulate PowerShell Get-TitleSessionToken using the exact regex literals extracted from win_shim.ps1
        tab_re = re.compile(r"^(?:\[\d+/\d+\]\s+|\d+:\d+(?:\.\d+)?\*?\s+|[\u25cf\u2022*]\s+)+")
        elev_re = re.compile(r"^(?:Administrator:\s+|\u7ba1\u7406\u5458:\s*)", re.IGNORECASE)
        shell_re = re.compile(
            r"^(?:(?:pwsh|powershell|cmd)\s*[\u00b7|]\s*|PS\s+(?:[A-Za-z]:[/\\]|~(?:[/\\]|$)|[/\\]{2})|[A-Za-z]:[/\\])",
            re.IGNORECASE,
        )
        # Ensure the exact regex strings appear verbatim in win_shim.ps1
        self.assertIn(r"^(?:\[\d+/\d+\]\s+|\d+:\d+(?:\.\d+)?\*?\s+|[\u25cf\u2022*]\s+)+", fn_body)
        self.assertIn(r"(?i)^(?:Administrator:\s+|\u7ba1\u7406\u5458:\s*)", fn_body)
        self.assertIn(
            r"(?i)^(?:(?:pwsh|powershell|cmd)\s*[\u00b7|]\s*|PS\s+(?:[A-Za-z]:[/\\]|~(?:[/\\]|$)|[/\\]{2})|[A-Za-z]:[/\\])",
            fn_body,
        )
        # M1: bare UUID branch excludes path separators (/ and \) consistently with Python & Swift
        self.assertIn(
            r"(?i)(?:^|[^0-9a-f/\\-])([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?=$|[^0-9a-f/\\-])",
            fn_body,
        )

        def _eval_ps_token(title: str) -> str:
            body = title.strip()
            while body:
                nxt = elev_re.sub("", tab_re.sub("", body).strip()).strip()
                if nxt == body:
                    break
                body = nxt
            if not body or shell_re.match(body):
                return ""
            hint = parse_window_title_hint(title)
            return hint.session_token if hint is not None else ""

        for forged in (
            "pwsh | C:/work/[#12345678]",
            "[1/2] Administrator: pwsh | C:/work/[#12345678]",
            "管理员: powershell | C:\\work\\[claude:#12345678]",
            "cmd | C:/work/12345678-1234-1234-1234-1234567890ab",
            r"PS C:\work\[#12345678]",
            "PS C:/work/[#12345678]",
            r"C:\work\[#12345678]",
            "C:/work/[#12345678]",
            "[2/3] 管理员: C:/work/[#12345678]",
            "PS ~/work/12345678-1111-4222-8333-444444444444",
            "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444",
            "[2/2] root@box:/mnt/12345678-1111-4222-8333-444444444444",
            r"C:\mnt\12345678-1111-4222-8333-444444444444",
            r"dev@win:C:\mnt\12345678-1111-4222-8333-444444444444",
            "~/12345678-1111-4222-8333-444444444444/sub",
        ):
            self.assertEqual(_eval_ps_token(forged), "", msg=forged)
            self.assertIsNone(parse_window_title_hint(forged), msg=forged)

        # Legitimate agent titles still extract token identically
        self.assertEqual(_eval_ps_token("claude · ~/repo [#12345678]"), "12345678")
        self.assertEqual(_eval_ps_token("agy · ~/repo [§abcdef] [@devbox]"), "abcdef")
        self.assertEqual(
            _eval_ps_token("codex 0196abcd-1111-4222-8333-444444444444"),
            "0196abcd-1111-4222-8333-444444444444",
        )
        self.assertEqual(
            _eval_ps_token("0196abcd-1111-4222-8333-444444444444 - codex"),
            "0196abcd-1111-4222-8333-444444444444",
        )

    def test_p0b_windows_mandatory_pid_created_at_and_no_forged_cmdline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-p0b-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            cl_sid = "11112222-3333-4444-5555-666677778888"
            cl_tp = home / ".claude" / "projects" / "proj" / f"{cl_sid}.jsonl"
            _write_claude_jsonl(cl_tp, cl_sid, r"C:\repos\app")
            agy_cid = "87654321-aaaa-bbbb-cccc-444455556666"
            pres = home / ".gemini" / "antigravity-cli" / "presence"
            pres.mkdir(parents=True)
            lock_f = pres / f"{agy_cid}.lock"
            lock_f.write_text("", encoding="utf-8")
            _write_agy_transcript(home, agy_cid, r"C:\repos\app")

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
            ):
                # 1. Write fails closed if pid_created_at cannot be obtained (0)
                with (
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=0),
                    self.assertRaises(ValueError),
                ):
                    session_registry.write_session_registry_entry(
                        rt,
                        cli="claude",
                        session_id=cl_sid,
                        jsonl_path=str(cl_tp),
                        cwd=r"C:\repos\app",
                        agent_pid=5001,
                    )

                # 2. Read fails closed when registry JSON omits pid_created_at or has pid_created_at=0
                sdir = rt / "sessions"
                sdir.mkdir(parents=True)
                for bad_ct in (None, 0):
                    rec: dict[str, object] = {
                        "cli": "claude",
                        "session_id": cl_sid,
                        "jsonl_path": str(cl_tp),
                        "cwd": "C:/repos/app",
                        "agent_pid": 5001,
                        "updated_at": 1_700_000_000.0,
                    }
                    if bad_ct is not None:
                        rec["pid_created_at"] = bad_ct
                    (sdir / "claude-11112222.json").write_text(json.dumps(rec), encoding="utf-8")
                    with (
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                        mock.patch.object(
                            _os_compat, "_snapshot_windows_process_parents", return_value={5001: (1, "claude.exe")}
                        ),
                        mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=444),
                    ):
                        hit, verdict = session_registry._lookup_in_registry_detailed(
                            TitleHint("11112222", False, cli="claude", explicit_cli=True),
                            [rt],
                            home,
                            root / "no-proc",
                        )
                        self.assertIsNone(hit, msg=f"bad_ct={bad_ct}")
                        self.assertTrue(verdict.stale_exited, msg=f"bad_ct={bad_ct}")
                        v_hit, _ = session_registry._validate_registry_record(
                            rec, expected_cli="claude", home=home, proc_root=root / "no-proc"
                        )
                        self.assertIsNone(v_hit, msg=f"bad_ct={bad_ct}")

                # 3. Unreadable native Windows cmdline MUST NOT forge [target_cli]
                cur_pid = os.getpid()
                table = {cur_pid: (7000, "powershell.exe"), 7000: (100, "claude.exe")}
                with (
                    mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=table),
                    mock.patch.object(_os_compat, "read_windows_process_cmdline", return_value=None),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=999),
                ):
                    self.assertEqual(
                        session_title._find_ancestor_cli(cur_pid, root / "no-proc", "claude"),
                        (0, []),
                    )
                    self.assertFalse(
                        session_title.update_claude_session(
                            {"session_id": cl_sid, "transcript_path": str(cl_tp), "cwd": r"C:\repos\app"},
                            home=home,
                            runtime_dir=rt,
                            start_pid=cur_pid,
                            env=_make_win_env(home),
                        )
                    )

                # 4. Readable cmdline but pid_created_at == 0 fails closed in both Claude & AGY hook updates
                with (
                    mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=table),
                    mock.patch.object(_os_compat, "read_windows_process_cmdline", return_value=["claude.exe"]),
                    mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=0),
                ):
                    self.assertFalse(
                        session_title.update_claude_session(
                            {"session_id": cl_sid, "transcript_path": str(cl_tp), "cwd": r"C:\repos\app"},
                            home=home,
                            runtime_dir=rt,
                            start_pid=cur_pid,
                            env=_make_win_env(home),
                        )
                    )

                agy_table = {cur_pid: (7001, "powershell.exe"), 7001: (100, "agy.exe")}
                held = _zerokit_file_lock.acquire(lock_f, blocking=False, shared=False)
                try:
                    with (
                        mock.patch.object(_os_compat, "_snapshot_windows_process_parents", return_value=agy_table),
                        mock.patch.object(_os_compat, "read_windows_process_cmdline", return_value=["agy.exe"]),
                        mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                        mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=0),
                    ):
                        self.assertFalse(
                            session_title.update_agy_session(
                                {"conversationId": agy_cid, "cwd": r"C:\repos\app"},
                                home=home,
                                runtime_dir=rt,
                                start_pid=cur_pid,
                                env=_make_win_env(home),
                            )
                        )
                finally:
                    held.release()

    def test_p0c_managed_hook_script_header_protection_and_cleanup_error_safety(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-p0c-") as td:
            root = Path(td)
            home = root / "home"
            cache = root / "cache"
            (home / ".claude").mkdir(parents=True)
            (home / ".gemini" / "config").mkdir(parents=True)
            script = home / ".agent-voice-input" / "hooks" / "session-hook.ps1"
            script.parent.mkdir(parents=True)
            user_custom = "# my custom user hook script\nWrite-Host 'keep me'\n"
            script.write_text(user_custom, encoding="ascii")

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
            ):
                # 1. Refuses to overwrite non-managed user script
                with self.assertRaises(ConfigError) as cm:
                    integrate_mod._ensure_windows_hook_script(script)
                self.assertIn("non-managed", str(cm.exception))
                self.assertEqual(script.read_text(encoding="ascii"), user_custom)

                # 2. Cleanup refuses to delete non-managed user script even if configs have no references
                integrate_mod._cleanup_windows_hook_script_if_unused(
                    script, home=home, env=None, home_explicit=True
                )
                self.assertTrue(script.is_file())
                self.assertEqual(script.read_text(encoding="ascii"), user_custom)

                # 3. Replace with managed script, then simulate broken/unreadable Claude config -> MUST NOT delete!
                script.write_text(integrate_mod.WINDOWS_SESSION_HOOK_SCRIPT, encoding="ascii")
                (home / ".claude" / "settings.json").write_text("{not valid json", encoding="utf-8")
                integrate_mod._cleanup_windows_hook_script_if_unused(
                    script, home=home, env=None, home_explicit=True
                )
                self.assertTrue(script.is_file())

                # Also when _resolve_target_file returns an error (e.g. directory at settings.json) -> MUST NOT delete!
                (home / ".claude" / "settings.json").unlink()
                (home / ".claude" / "settings.json").mkdir()
                integrate_mod._cleanup_windows_hook_script_if_unused(
                    script, home=home, env=None, home_explicit=True
                )
                self.assertTrue(script.is_file())

                # Once Claude config is clean/absent and AGY config is clean/absent, managed script IS cleaned up
                (home / ".claude" / "settings.json").rmdir()
                integrate_mod._cleanup_windows_hook_script_if_unused(
                    script, home=home, env=None, home_explicit=True
                )
                self.assertFalse(script.exists())

    def test_p1b_custom_agent_voice_input_home_install_idempotent_and_uninstall_symmetry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-p1b-") as td:
            root = Path(td)
            home = root / "home"
            custom_app = root / "avi_home"
            cache = root / "cache"
            (home / ".claude").mkdir(parents=True)
            (home / ".gemini" / "config").mkdir(parents=True)
            env = {
                "USERPROFILE": str(home),
                "AGENT_VOICE_INPUT_HOME": str(custom_app),
            }

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
            ):
                # 1. First install writes script under custom AGENT_VOICE_INPUT_HOME
                a1 = {
                    a.cli: a
                    for a in integrate_mod.apply_integrations(
                        ["claude", "agy"], env=env, cache_dir=cache, platform="windows", which_fn=lambda _: None
                    )
                }
                self.assertEqual(a1["claude"].action, "installed")
                self.assertEqual(a1["agy"].action, "installed")
                custom_script = custom_app / "hooks" / "session-hook.ps1"
                self.assertTrue(custom_script.is_file())
                self.assertTrue(
                    custom_script.read_text(encoding="ascii").startswith(
                        integrate_mod.WINDOWS_SESSION_HOOK_MANAGED_HEADER
                    )
                )

                # 2. inspect_integrations recognizes custom home hooks as configured
                st = {
                    s.cli: s
                    for s in integrate_mod.inspect_integrations(
                        env=env, platform="windows", targets=("claude", "agy"), which_fn=lambda _: None
                    )
                }
                self.assertTrue(st["claude"].configured)
                self.assertTrue(st["agy"].configured)

                # 3. Second install is 100% idempotent (no duplicate Claude entry, no AGY namespace conflict!)
                a2 = {
                    a.cli: a
                    for a in integrate_mod.apply_integrations(
                        ["claude", "agy"], env=env, cache_dir=cache, platform="windows", which_fn=lambda _: None
                    )
                }
                self.assertEqual(a2["claude"].action, "already_configured")
                self.assertEqual(a2["agy"].action, "already_configured")
                cl_data = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
                self.assertEqual(len(cl_data["hooks"]["SessionStart"]), 1)

                # 4. Uninstall cleanly removes both configs AND deletes custom_script
                u1 = {
                    a.cli: a
                    for a in integrate_mod.apply_integrations(
                        ["claude", "agy"],
                        uninstall=True,
                        env=env,
                        cache_dir=cache,
                        platform="windows",
                        which_fn=lambda _: None,
                    )
                }
                self.assertEqual(u1["claude"].action, "uninstalled")
                self.assertEqual(u1["agy"].action, "uninstalled")
                self.assertEqual(json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8")), {})
                self.assertEqual(json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8")), {})
                self.assertFalse(custom_script.exists())

    def test_p1d_ps_profile_ancestors_checked_strictly_top_down(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-p1d-") as td:
            root = Path(td)
            home = root / "home"
            ps7_dir = home / "Documents" / "PowerShell"
            ps7_dir.mkdir(parents=True)
            ps7 = ps7_dir / "Microsoft.PowerShell_profile.ps1"
            real_lstat = os.lstat
            seen: list[str] = []

            def _fake_lstat(p: object) -> object:
                p_norm = str(p).replace("\\", "/")
                seen.append(p_norm)
                if p_norm.endswith("/Documents"):
                    return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_reparse_tag=0xA0000003)
                return real_lstat(p)  # type: ignore[arg-type]

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(integrate_mod.os, "lstat", side_effect=_fake_lstat),
            ):
                err = integrate_mod._check_safe_ps_profile_ancestors(ps7, home)
            self.assertIn("symlink/reparse", err)
            self.assertTrue(any(p.endswith("/Documents") for p in seen))
            self.assertFalse(
                any(p.endswith("/Documents/PowerShell") for p in seen),
                msg=f"must reject parent reparse dir before probing child: {seen}",
            )

    def test_p1e_codex_uuid_blocked_for_claude_agy_titles_and_empty_meta_sid_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-p1e-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            repo = home / "repos" / "my-app"
            repo.mkdir(parents=True)
            codex_sid = "abcdef12-3456-7890-abcd-ef1234567890"
            codex_tp = home / ".codex" / "sessions" / "2026" / "12" / "18" / f"rollout-2026-{codex_sid}.jsonl"
            _write_codex_rollout(codex_tp, codex_sid, str(repo))

            # Codex file with source="cli" but missing/empty session_meta.id
            empty_sid = "11112222-3333-4444-5555-666677778888"
            empty_meta_tp = home / ".codex" / "sessions" / "2026" / "12" / "18" / f"rollout-2026-{empty_sid}.jsonl"
            empty_meta_tp.parent.mkdir(parents=True, exist_ok=True)
            empty_meta_tp.write_text(
                json.dumps({"type": "session_meta", "payload": {"source": "cli", "cwd": str(repo)}}) + "\n",
                encoding="utf-8",
            )

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                mock.patch.object(
                    _os_compat, "_snapshot_windows_process_parents", return_value={6003: (1, "codex.exe")}
                ),
                mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=60030001),
            ):
                # Write live Codex registry entry for codex_sid
                session_registry.write_session_registry_entry(
                    rt,
                    cli="codex",
                    session_id=codex_sid,
                    jsonl_path=str(codex_tp),
                    cwd=str(repo),
                    agent_pid=6003,
                )
                tracker = session_ctx.SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=root / "no-proc",
                    env=_make_win_env(home),
                )
                # Claude/AGY inferred title containing live registered Codex UUID MUST NOT hit Codex!
                self.assertIsNone(
                    tracker.resolve_session(f"claude · demo {codex_sid}", window_process="WindowsTerminal.exe")
                )
                self.assertIsNone(
                    tracker.resolve_session(f"agy · demo {codex_sid}", window_process="WindowsTerminal.exe")
                )
                # Direct codex title DOES match
                m_cx = tracker.resolve_session(f"codex · demo {codex_sid}", window_process="WindowsTerminal.exe")
                self.assertIsNotNone(m_cx)
                assert m_cx is not None
                self.assertEqual(m_cx.cli, "codex")

                # Codex record with source="cli" and empty meta_sid MUST be blocked in both registry & storage
                bad_rec = {
                    "cli": "codex",
                    "session_id": empty_sid,
                    "jsonl_path": str(empty_meta_tp),
                    "cwd": str(repo),
                    "agent_pid": 6003,
                    "pid_created_at": 60030001,
                    "updated_at": 1_700_000_000.0,
                }
                v_bad, _ = session_registry._validate_registry_record(
                    bad_rec, expected_cli="codex", home=home, proc_root=root / "no-proc"
                )
                self.assertIsNone(v_bad)
                storage_bad = session_discovery._collect_codex_storage_matches(
                    home,
                    matched_by="title_uuid",
                    file_glob=f"rollout-*-{empty_sid}.jsonl",
                    fallback_sid=empty_sid,
                    codex_names={},
                )
                self.assertEqual(storage_bad, [])

    def test_p1f_bare_drive_forward_slash_unc_prompt_and_dim_suffix_preservation(self) -> None:
        # Bare drive titles are explicit Windows shell titles -> no fingerprint parsing
        for bare in (r"C:\work\[#12345678]", "C:/work/[#12345678]", r"[1/2] Administrator: C:\work\[#12345678]"):
            self.assertTrue(remote_foreground.is_explicit_windows_shell_title(bare), msg=bare)
            self.assertIsNone(parse_window_title_hint(bare), msg=bare)

        # extract_local_prompt_cwd supports forward slashes AND preserves `-800x600` in path components
        self.assertEqual(
            remote_foreground.extract_local_prompt_cwd("C:/repos/my-app", (), allow_windows_shell=True),
            "C:/repos/my-app",
        )
        self.assertEqual(
            remote_foreground.extract_local_prompt_cwd(
                "pwsh | C:/work/project-800x600", (), allow_windows_shell=True
            ),
            "C:/work/project-800x600",
        )
        self.assertEqual(
            remote_foreground.extract_local_prompt_cwd(
                r"PS C:\work\project-800x600>", (), allow_windows_shell=True
            ),
            r"C:\work\project-800x600",
        )

        # voice-prompt.ps1 uses 'pwsh | \\unc' for UNC (triggers is_windows_unc_title remote veto) and 'pwsh | -' fallback
        prompt_text = (REPO_ROOT / "integrations" / "powershell" / "voice-prompt.ps1").read_text(encoding="ascii")
        self.assertIn(r"$title = 'pwsh | \\unc'", prompt_text)
        self.assertIn("$title = 'pwsh | -'", prompt_text)
        self.assertNotIn("$title = 'pwsh'\n", prompt_text)
        self.assertTrue(remote_foreground.is_windows_unc_title(r"pwsh | \\unc"))
        self.assertIsNone(remote_foreground.extract_local_prompt_cwd(r"pwsh | \\unc", (), allow_windows_shell=True))
        self.assertIsNone(remote_foreground.extract_local_prompt_cwd("pwsh | -", (), allow_windows_shell=True))

        # WSL2 vetoes bare forward-slash drive title, UNC managed title, and fallback managed title
        with tempfile.TemporaryDirectory(prefix="avi-m2b-p1f-wsl-") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=False),
                mock.patch.object(_os_compat, "current_posix_uid", return_value=1000),
            ):
                tracker = session_ctx.SessionTracker(
                    home_dir=home,
                    runtime_dir=root / "rt",
                    proc_root=root / "no-proc",
                    env={"HOME": str(home), "WSL_DISTRO_NAME": "Ubuntu"},
                )
                for title in ("C:/repos/my-app", r"pwsh | \\unc", "pwsh | -"):
                    self.assertIsNone(tracker.resolve_session(title, window_process="WindowsTerminal.exe"), msg=title)
                    self.assertTrue(tracker.last_sync_remote_vetoed, msg=title)

    def test_p1_lifecycle_uninstall_ps1_purge_removes_external_hooks_and_is_ascii(self) -> None:
        raw = (REPO_ROOT / "uninstall.ps1").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(b <= 0x7F for b in raw))
        text = raw.decode("ascii")
        self.assertNotIn("`e", text)
        self.assertNotIn("??", text)
        self.assertNotIn("&&", text)
        self.assertNotIn("||", text)
        # Help text documents hook failure / remaining managed hook script blocking -Purge
        self.assertIn("hooks\\session-hook.ps1 remains on disk", text)
        # -DryRun -Purge checks Find-ManagedHookScripts when CLI is absent and records dryErrors
        idx_dry = text.index("if ($DryRun) {")
        idx_live = text.index("# 1. Gracefully stop running daemon")
        dry_block = text[idx_dry:idx_live]
        self.assertIn("$dryManagedHooks = Find-ManagedHookScripts $purgeSnapshot", dry_block)
        self.assertIn("$dryErrors.Add($msg)", dry_block)
        # Live flow: integrate --uninstall for claude, agy, powershell BEFORE Step 3 package removal,
        # re-checks Find-ManagedHookScripts AFTER integrate --uninstall even on exit 0,
        # skips Step 3 package uninstall when $hookUninstallFailed, and blocks -Purge in Step 4.
        idx_hook = text.index('Arguments @("integrate", "--uninstall", "--cli", $hookCli, "--json")')
        idx_post_check = text.index("$remainingManagedHooks = Find-ManagedHookScripts $purgeSnapshot")
        idx_pkg = text.index("# 3. Uninstall package")
        idx_skip_pkg = text.index("if ($hookUninstallFailed) {", idx_pkg)
        idx_purge = text.index("# 4. Preserve or purge verified default AVI directories")
        self.assertLess(idx_hook, idx_post_check)
        self.assertLess(idx_post_check, idx_pkg)
        self.assertLess(idx_pkg, idx_skip_pkg)
        self.assertLess(idx_skip_pkg, idx_purge)
        self.assertIn('@("claude", "agy", "powershell")', text)
        self.assertIn("$hookUninstallFailed = $false", text)
        self.assertIn("if ($hookRes.timed_out -or $hookRes.exit_code -ne 0)", text)
        self.assertIn("$managedHooks = Find-ManagedHookScripts $purgeSnapshot", text)
        self.assertIn("# agent-voice-input managed session-hook", text)
        self.assertIn("if ($Purge -and ($pkgUninstallFailed -or $hookUninstallFailed))", text)
        # Docs stay in sync on legacy AGY configs and uninstall.ps1 -Purge blocking behavior
        readme_en = (REPO_ROOT / "integrations" / "README.md").read_text(encoding="utf-8")
        readme_zh = (REPO_ROOT / "integrations" / "README.zh-CN.md").read_text(encoding="utf-8")
        self.assertIn("blocking package uninstall and data purge", readme_en)
        self.assertIn("~/.gemini/hooks.json", readme_en)
        self.assertIn("阻断包卸载与数据目录清理", readme_zh)
        self.assertIn("~/.gemini/hooks.json", readme_zh)

    def test_r4_p1_01_legacy_agy_all_uninstall_exit_zero_keeps_script_and_cleans_on_retry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-r4-p101-") as td:
            root = Path(td)
            home = root / "home"
            local_app = root / "localappdata"
            app_dir = local_app / "agent-voice-input"
            home.mkdir()
            env = {
                "USERPROFILE": str(home),
                "LOCALAPPDATA": str(local_app),
                "PATH": "",
            }
            script = app_dir / "hooks" / "session-hook.ps1"
            agy_cmd, err = integrate_mod._build_windows_hook_command(script, "agy")
            self.assertEqual(err, "")
            assert agy_cmd is not None

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(_os_compat, "_query_windows_known_documents_dir", return_value=""),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                acts = integrate_mod.apply_integrations(
                    ["claude"],
                    env=env,
                    cache_dir=root / "cache",
                    platform="windows",
                    which_fn=lambda c: f"C:/bin/{c}.exe",
                )
                self.assertEqual([a.action for a in acts], ["installed"])
                self.assertTrue(script.is_file())

                # Legacy .gemini/hooks.json references managed script while primary AGY config is absent
                legacy_hooks = home / ".gemini" / "hooks.json"
                legacy_hooks.parent.mkdir(parents=True, exist_ok=True)
                legacy_hooks.write_text(
                    json.dumps({"SessionStart": [{"type": "command", "command": agy_cmd}]}),
                    encoding="utf-8",
                )

                # Simulate uninstall.ps1 invoking all three `integrate --uninstall --cli <x> --json` commands
                exit_codes: dict[str, int] = {}
                for target_cli in ("claude", "agy", "powershell"):
                    buf = io.StringIO()
                    with mock.patch.object(sys, "stdout", buf):
                        exit_codes[target_cli] = cli_setup._cmd_integrate(
                            cli_targets=[target_cli],
                            uninstall=True,
                            as_json=True,
                            env=env,
                            cache_dir=root / "cache",
                            platform="windows",
                            which_fn=lambda c: f"C:/bin/{c}.exe",
                        )
                    payload = json.loads(buf.getvalue())
                    self.assertTrue(payload["ok"], msg=target_cli)
                # All three CLI commands exit 0, yet managed script MUST remain on disk so
                # uninstall.ps1's post-loop Find-ManagedHookScripts check blocks package/data purge!
                self.assertEqual(exit_codes, {"claude": 0, "agy": 0, "powershell": 0})
                self.assertTrue(script.is_file())

                # Once the user removes the legacy AGY reference and retries, `integrate --uninstall --cli agy`
                # (even when primary config is not_configured) cleans up the orphaned managed script so
                # uninstall.ps1 -Purge can proceed on retry.
                legacy_hooks.unlink()
                retry_acts = integrate_mod.apply_integrations(
                    ["agy"],
                    uninstall=True,
                    env=env,
                    cache_dir=root / "cache",
                    platform="windows",
                    which_fn=lambda c: f"C:/bin/{c}.exe",
                )
                self.assertEqual([a.action for a in retry_acts], ["not_configured"])
                self.assertFalse(script.exists())

    def test_r3_p1_03_agy_legacy_configs_prevent_unlinking_windows_hook_script(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-r3-p103-") as td:
            root = Path(td)
            home = root / "home"
            custom_app = root / "custom-voice-home"
            home.mkdir()
            env = {
                "USERPROFILE": str(home),
                "AGENT_VOICE_INPUT_HOME": str(custom_app),
            }
            script = custom_app / "hooks" / "session-hook.ps1"
            agy_cmd, err = integrate_mod._build_windows_hook_command(script, "agy")
            self.assertEqual(err, "")
            assert agy_cmd is not None

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
            ):
                # Install Claude hook -> writes managed session-hook.ps1
                acts = integrate_mod.apply_integrations(
                    ["claude"],
                    env=env,
                    cache_dir=root / "cache",
                    platform="windows",
                    which_fn=lambda c: f"C:/bin/{c}.exe",
                )
                self.assertEqual([a.action for a in acts], ["installed"])
                self.assertTrue(script.is_file())

                # 1. Legacy .gemini/hooks.json references managed script -> uninstalling Claude MUST keep script
                legacy_hooks = home / ".gemini" / "hooks.json"
                legacy_hooks.parent.mkdir(parents=True, exist_ok=True)
                legacy_hooks.write_text(
                    json.dumps({"SessionStart": [{"type": "command", "command": agy_cmd}]}),
                    encoding="utf-8",
                )
                acts_rm = integrate_mod.apply_integrations(
                    ["claude"],
                    uninstall=True,
                    env=env,
                    cache_dir=root / "cache",
                    platform="windows",
                    which_fn=lambda c: f"C:/bin/{c}.exe",
                )
                self.assertEqual([a.action for a in acts_rm], ["uninstalled"])
                self.assertTrue(script.is_file(), "legacy .gemini/hooks.json reference must block unlink")

                # 2. Legacy .gemini/settings.json reference OR corrupt legacy JSON also blocks unlink
                legacy_hooks.write_text("{not valid json", encoding="utf-8")
                integrate_mod._cleanup_windows_hook_script_if_unused(
                    script, home=home, env=env, home_explicit=False
                )
                self.assertTrue(script.is_file(), "corrupt legacy .gemini/hooks.json must fail-closed")

                legacy_hooks.unlink()
                legacy_settings = home / ".gemini" / "settings.json"
                legacy_settings.write_text(
                    json.dumps({"hooks": {"SessionStart": [{"type": "command", "command": agy_cmd}]}}),
                    encoding="utf-8",
                )
                integrate_mod._cleanup_windows_hook_script_if_unused(
                    script, home=home, env=env, home_explicit=False
                )
                self.assertTrue(script.is_file(), "legacy .gemini/settings.json reference must block unlink")

                # 3. Once legacy configs are cleared, cleanup safely removes the managed script
                legacy_settings.unlink()
                integrate_mod._cleanup_windows_hook_script_if_unused(
                    script, home=home, env=env, home_explicit=False
                )
                self.assertFalse(script.exists())

    def test_r3_p1_04_windows_documents_dir_rejects_child_reparse_before_is_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-r3-p104-") as td:
            root = Path(td)
            home = root / "home"
            home_docs = home / "Documents"
            od_root = root / "OneDrive"
            od_docs = od_root / "Documents"
            od_ps = od_docs / "PowerShell"
            home_docs.mkdir(parents=True)
            od_ps.mkdir(parents=True)
            env = {"USERPROFILE": str(home), "OneDrive": str(od_root)}

            real_lstat = os.lstat
            real_is_dir = Path.is_dir
            is_dir_seen: list[str] = []

            def _tracking_is_dir(self_path: Path) -> bool:
                is_dir_seen.append(str(self_path).replace("\\", "/"))
                return real_is_dir(self_path)

            def _reparse_od_ps_lstat(p: object) -> object:
                p_norm = str(p).replace("\\", "/")
                if p_norm.endswith("/OneDrive/Documents/PowerShell"):
                    return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_reparse_tag=0xA0000003)
                return real_lstat(p)  # type: ignore[arg-type]

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "_query_windows_known_documents_dir", return_value=""),
                mock.patch.object(_os_compat.os, "lstat", side_effect=_reparse_od_ps_lstat),
                mock.patch.object(Path, "is_dir", autospec=True, side_effect=_tracking_is_dir),
            ):
                resolved = _os_compat.windows_documents_dir(home, env, home_explicit=False)
            self.assertEqual(resolved, home_docs)
            self.assertFalse(
                any(p.endswith("/OneDrive/Documents/PowerShell") for p in is_dir_seen),
                msg=f"must not call is_dir on reparse child before lstat check: {is_dir_seen}",
            )

            # Also verify home/Documents reparse point is rejected before Path.is_dir()
            is_dir_seen.clear()

            def _reparse_home_docs_lstat(p: object) -> object:
                p_norm = str(p).replace("\\", "/")
                if p_norm.endswith("/OneDrive/Documents/PowerShell") or p_norm.endswith("/home/Documents"):
                    return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_reparse_tag=0xA0000003)
                return real_lstat(p)  # type: ignore[arg-type]

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "_query_windows_known_documents_dir", return_value=""),
                mock.patch.object(_os_compat.os, "lstat", side_effect=_reparse_home_docs_lstat),
                mock.patch.object(Path, "is_dir", autospec=True, side_effect=_tracking_is_dir),
            ):
                resolved2 = _os_compat.windows_documents_dir(home, env, home_explicit=False)
            self.assertEqual(resolved2, od_docs)
            self.assertFalse(
                any(p.endswith("/home/Documents") for p in is_dir_seen),
                msg=f"must not call is_dir on reparse home/Documents: {is_dir_seen}",
            )

    def test_r3_p2_02_custom_app_home_detected_by_inspect_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-r3-p202-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            custom_app = root / "custom_voice_dir"
            home.mkdir()
            rt.mkdir()
            env = {
                "USERPROFILE": str(home),
                "AGENT_VOICE_INPUT_HOME": str(custom_app),
                "PATH": "",
            }
            custom_script = custom_app / "hooks" / "session-hook.ps1"

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(_os_compat, "_query_windows_known_documents_dir", return_value=""),
            ):
                acts = integrate_mod.apply_integrations(
                    ["claude", "agy"],
                    env=env,
                    cache_dir=root / "cache",
                    platform="windows",
                    which_fn=lambda c: f"C:/bin/{c}.exe",
                )
                self.assertEqual([a.action for a in acts], ["installed", "installed"])
                self.assertTrue(custom_script.is_file())

                insp = {
                    s.cli: s
                    for s in integrate_mod.inspect_integrations(
                        env=env,
                        platform="windows",
                        which_fn=lambda c: f"C:/bin/{c}.exe",
                    )
                }
                self.assertTrue(insp["claude"].configured)
                self.assertTrue(insp["agy"].configured)

                summary = cli_doctor._inspect_hook_summary(env, rt, platform_kind="windows")
                self.assertIn("claude", summary)
                self.assertIn("gemini/agy", summary)

                # Invalid AGENT_VOICE_INPUT_HOME must degrade gracefully without raising in doctor summary
                bad_env = {**env, "AGENT_VOICE_INPUT_HOME": "relative/bad"}
                bad_summary = cli_doctor._inspect_hook_summary(bad_env, rt, platform_kind="windows")
                self.assertIn("hooks=", bad_summary)

    def test_r3_p2_03_codex_free_title_with_claude_or_agy_word_still_hits_codex(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-r3-p203-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            repo = home / "repos" / "my-app"
            repo.mkdir(parents=True)
            codex_sid = "abcdef12-3456-7890-abcd-ef1234567890"
            codex_tp = home / ".codex" / "sessions" / "2026" / "12" / "18" / f"rollout-2026-{codex_sid}.jsonl"
            _write_codex_rollout(codex_tp, codex_sid, str(repo))

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                mock.patch.object(
                    _os_compat, "_snapshot_windows_process_parents", return_value={6009: (1, "codex.exe")}
                ),
                mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=60090001),
            ):
                session_registry.write_session_registry_entry(
                    rt,
                    cli="codex",
                    session_id=codex_sid,
                    jsonl_path=str(codex_tp),
                    cwd=str(repo),
                    agent_pid=6009,
                )
                tracker = session_ctx.SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=root / "no-proc",
                    env=_make_win_env(home),
                )
                # Free-text Codex thread titles mentioning "Claude" or "AGY" MUST still resolve Codex
                for free_title in (
                    f"\u280b my-app \u00b7 Fix Claude integration \u00b7 {codex_sid}",
                    f"my-app \u00b7 Review AGY hooks \u00b7 {codex_sid}",
                    f"\u280b Claude integration notes \u00b7 {codex_sid}",
                ):
                    hint = parse_window_title_hint(free_title)
                    self.assertIsNotNone(hint, msg=free_title)
                    assert hint is not None
                    self.assertFalse(hint.structured_cli_prefix, msg=free_title)
                    m = tracker.resolve_session(free_title, window_process="WindowsTerminal.exe")
                    self.assertIsNotNone(m, msg=free_title)
                    assert m is not None
                    self.assertEqual(m.cli, "codex", msg=free_title)
                    self.assertEqual(m.session_id, codex_sid, msg=free_title)

                # Structured Claude/AGY prefixes MUST still block Codex cross-match
                for blocked_title in (
                    f"claude \u00b7 demo {codex_sid}",
                    f"agy \u00b7 demo {codex_sid}",
                    f"\u2733 Claude Code \u00b7 demo {codex_sid}",
                    f"Antigravity \u00b7 demo {codex_sid}",
                    f"[claude:{codex_sid}]",
                ):
                    hint_b = parse_window_title_hint(blocked_title)
                    self.assertIsNotNone(hint_b, msg=blocked_title)
                    assert hint_b is not None
                    self.assertTrue(hint_b.structured_cli_prefix, msg=blocked_title)
                    self.assertIsNone(
                        tracker.resolve_session(blocked_title, window_process="WindowsTerminal.exe"),
                        msg=blocked_title,
                    )

    def test_r4_p1_02_and_p2_03_prefixed_structured_titles_and_hookless_codex_uuid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2b-r4-titles-") as td:
            root = Path(td)
            home = root / "home"
            rt_empty = root / "runtime-empty"
            rt_reg = root / "runtime-reg"
            repo = home / "repos" / "my-app"
            repo.mkdir(parents=True)
            codex_sid = "11223344-5566-7788-99aa-bbccddeeff00"
            codex_tp = home / ".codex" / "sessions" / "2026" / "12" / "18" / f"rollout-2026-{codex_sid}.jsonl"
            _write_codex_rollout(codex_tp, codex_sid, str(repo))

            # Unregistered Claude transcript on disk: native Windows MUST stay fail-closed for Claude/AGY
            claude_sid = "aa11bb22-3344-5566-7788-9900aabbccdd"
            claude_tp = home / ".claude" / "projects" / "my-app" / f"{claude_sid}.jsonl"
            _write_claude_jsonl(claude_tp, claude_sid, str(repo))

            free_codex_titles = (
                f"my-app \u00b7 Fix CLI integration {codex_sid}",
                f"my-app \u00b7 Fix Claude integration {codex_sid}",
                f"my-app \u00b7 Review AGY hooks {codex_sid}",
                f"Claude integration notes {codex_sid}",
                f"Claude Code integration notes \u00b7 {codex_sid}",
                f"claude-tools \u00b7 demo {codex_sid}",
                f"agy-cli \u00b7 demo {codex_sid}",
                f"Administrator: claude-tools \u00b7 demo {codex_sid}",
                f"1:2* agy-cli \u00b7 demo {codex_sid}",
            )
            blocked_structured_titles = (
                f"claude \u00b7 demo {codex_sid}",
                f"agy \u00b7 demo {codex_sid}",
                f"[1/2] claude \u00b7 demo {codex_sid}",
                f"Administrator: claude \u00b7 demo {codex_sid}",
                f"\u7ba1\u7406\u5458: agy \u00b7 demo {codex_sid}",
                f"[1/2] Administrator: agy \u00b7 demo {codex_sid}",
                f"1:2* agy \u00b7 demo {codex_sid}",
                f"Administrator: \u2733 Claude Code \u00b7 demo {codex_sid}",
                f"claude - demo {codex_sid}",
                f"agy | demo {codex_sid}",
                f"claude: demo {codex_sid}",
                f"Administrator: [claude:{codex_sid}]",
                f"[agy:{codex_sid}]",
            )

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(_os_compat, "probe_pid_liveness", return_value="alive"),
                mock.patch.object(
                    _os_compat, "_snapshot_windows_process_parents", return_value={6010: (1, "codex.exe")}
                ),
                mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=60100001),
            ):
                # 1. Hookless native Windows (NO registry entry at all)
                tracker_hookless = session_ctx.SessionTracker(
                    home_dir=home,
                    runtime_dir=rt_empty,
                    proc_root=root / "no-proc",
                    env=_make_win_env(home),
                )
                for title in free_codex_titles:
                    hint = parse_window_title_hint(title)
                    self.assertIsNotNone(hint, msg=title)
                    assert hint is not None
                    self.assertFalse(hint.structured_cli_prefix, msg=title)
                    self.assertIn("codex", session_registry._candidate_clis_for_hint(hint), msg=title)
                    m = tracker_hookless.resolve_session(title, window_process="WindowsTerminal.exe")
                    self.assertIsNotNone(m, msg=f"hookless Codex should match: {title}")
                    assert m is not None
                    self.assertEqual(m.cli, "codex", msg=title)
                    self.assertEqual(m.session_id, codex_sid, msg=title)

                for title in blocked_structured_titles:
                    hint = parse_window_title_hint(title)
                    self.assertIsNotNone(hint, msg=title)
                    assert hint is not None
                    self.assertTrue(hint.structured_cli_prefix, msg=title)
                    self.assertNotIn("codex", session_registry._candidate_clis_for_hint(hint), msg=title)
                    self.assertIsNone(
                        session_registry._lookup_by_full_uuid(hint, home, root / "no-proc"),
                        msg=f"disk UUID lookup must exclude codex: {title}",
                    )
                    self.assertIsNone(
                        tracker_hookless.resolve_session(title, window_process="WindowsTerminal.exe"),
                        msg=f"hookless lookup must block codex: {title}",
                    )

                # Unregistered Claude UUID on native Windows MUST NOT fall back to disk
                for claude_title in (
                    f"claude \u00b7 demo {claude_sid}",
                    f"Administrator: claude \u00b7 demo {claude_sid}",
                    f"[claude:{claude_sid}]",
                ):
                    self.assertIsNone(
                        tracker_hookless.resolve_session(claude_title, window_process="WindowsTerminal.exe"),
                        msg=f"unregistered Claude UUID must fail closed: {claude_title}",
                    )

                # 2. With live Codex registry entry: structured prefixed Claude/AGY titles still MUST NOT hijack Codex
                session_registry.write_session_registry_entry(
                    rt_reg,
                    cli="codex",
                    session_id=codex_sid,
                    jsonl_path=str(codex_tp),
                    cwd=str(repo),
                    agent_pid=6010,
                )
                tracker_reg = session_ctx.SessionTracker(
                    home_dir=home,
                    runtime_dir=rt_reg,
                    proc_root=root / "no-proc",
                    env=_make_win_env(home),
                )
                for title in free_codex_titles:
                    m = tracker_reg.resolve_session(title, window_process="WindowsTerminal.exe")
                    self.assertIsNotNone(m, msg=f"registered Codex should match: {title}")
                    assert m is not None
                    self.assertEqual(m.cli, "codex", msg=title)
                    self.assertEqual(m.session_id, codex_sid, msg=title)

                for title in blocked_structured_titles:
                    self.assertIsNone(
                        tracker_reg.resolve_session(title, window_process="WindowsTerminal.exe"),
                        msg=f"registered Codex must be excluded for structured title: {title}",
                    )

    def test_p2_profile_no_newline_whitespace_roundtrip_config_error_and_hook_budget(self) -> None:
        # 1. Exact roundtrip across all 4 encodings for no-trailing-newline & whitespace-only profiles
        for orig in ("ls", "   ", "   \r\n", "\r\n", "\n", "", "ls\r\n"):
            for enc in ("utf-8", "utf-8-sig", "utf-16-le-bom", "utf-16-be-bom"):
                orig_bytes = integrate_mod._encode_ps_profile_text(orig, enc)
                patched, ch1, err1 = integrate_mod._patch_ps_profile_text(orig, uninstall=False)
                self.assertEqual(err1, "", msg=(orig, enc))
                self.assertTrue(ch1, msg=(orig, enc))
                assert patched is not None
                unpatched, ch2, err2 = integrate_mod._patch_ps_profile_text(patched, uninstall=True)
                self.assertEqual(err2, "", msg=(orig, enc))
                self.assertTrue(ch2, msg=(orig, enc))
                self.assertEqual(unpatched, orig, msg=(orig, enc))
                self.assertEqual(
                    integrate_mod._encode_ps_profile_text(unpatched or "", enc),
                    orig_bytes,
                    msg=(orig, enc),
                )

        # 2. Invalid relative AGENT_VOICE_INPUT_HOME must NOT break independent powershell/codex dry-run,
        #    and claude/agy return structured IntegrationAction(error) instead of uncaught ConfigError
        with tempfile.TemporaryDirectory(prefix="avi-m2b-p2-cfg-") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            bad_env = {
                "USERPROFILE": str(home),
                "AGENT_VOICE_INPUT_HOME": "relative/not-abs",
            }
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
            ):
                ps_dry = integrate_mod.apply_integrations(
                    ["powershell", "codex"],
                    dry_run=True,
                    env=bad_env,
                    cache_dir=root / "cache",
                    platform="windows",
                    which_fn=lambda _: None,
                )
                self.assertEqual([a.action for a in ps_dry], ["would_install", "would_install"])
                # JSON serialization works cleanly
                json.dumps(integrate_mod.format_actions_json(ps_dry))

                cl_err = integrate_mod.apply_integrations(
                    ["claude", "agy"],
                    dry_run=True,
                    env=bad_env,
                    cache_dir=root / "cache",
                    platform="windows",
                    which_fn=lambda _: None,
                )
                self.assertEqual([a.action for a in cl_err], ["error", "error"])
                self.assertIn("absolute path", cl_err[0].detail)

        # 3. session-hook.ps1 starts async output reads BEFORE bounded async stdin write under shared budget,
        #    sets BOM-less UTF-8 InputEncoding for chcp 65001, and closes BaseStream directly (never StreamWriter)
        hook_text = (REPO_ROOT / "integrations" / "powershell" / "session-hook.ps1").read_text(encoding="ascii")
        self.assertTrue(hook_text.startswith(integrate_mod.WINDOWS_SESSION_HOOK_MANAGED_HEADER))
        self.assertLess(hook_text.index("ReadToEndAsync()"), hook_text.index("WriteAsync("))
        self.assertIn("Stopwatch", hook_text)
        self.assertIn("$budgetMs = 4000", hook_text)
        self.assertIn("try { [Console]::InputEncoding = $utf8NoBom } catch {}", hook_text)
        self.assertLess(hook_text.index("[Console]::InputEncoding = $utf8NoBom"), hook_text.index("$proc.Start()"))
        self.assertIn("$baseIn = $proc.StandardInput.BaseStream", hook_text)
        self.assertIn("$baseIn.Close()", hook_text)
        self.assertNotIn("$proc.StandardInput.Close()", hook_text)
        self.assertEqual(hook_text, integrate_mod.WINDOWS_SESSION_HOOK_SCRIPT)

        # 4. Receiver-side defense in depth: run_session_hook strips leading UTF-8 BOM (\xef\xbb\xbf / \ufeff)
        #    both from raw stdin bytes and from stdin_text without silently swallowing JSONDecodeError
        seen_claude: list[dict[str, object]] = []
        seen_agy: list[dict[str, object]] = []
        raw_claude_bom = b"\xef\xbb\xbf" + json.dumps(
            {"session_id": "a1b2c3d4-1111-2222-3333-444444444444", "cwd": r"C:\项目\语音"},
            ensure_ascii=False,
        ).encode("utf-8")
        str_agy_bom = "\ufeff" + json.dumps(
            {"conversationId": "b1b2c3d4-1111-2222-3333-444444444444", "workspacePaths": [r"C:\项目\语音"]},
            ensure_ascii=False,
        )
        fake_stdin = SimpleNamespace(buffer=io.BytesIO(raw_claude_bom))
        with (
            mock.patch.object(session_title, "update_claude_session", side_effect=lambda d, **kw: seen_claude.append(dict(d)) or True),
            mock.patch.object(session_title, "update_agy_session", side_effect=lambda d, **kw: seen_agy.append(dict(d)) or True),
            mock.patch.object(session_title.sys, "stdin", fake_stdin),
        ):
            self.assertEqual(session_title.run_session_hook("claude", quiet_stdout=True), 0)
            self.assertEqual(session_title.run_session_hook("agy", stdin_text=str_agy_bom, quiet_stdout=True), 0)
        self.assertEqual(len(seen_claude), 1)
        self.assertEqual(seen_claude[0]["session_id"], "a1b2c3d4-1111-2222-3333-444444444444")
        self.assertEqual(seen_claude[0]["cwd"], r"C:\项目\语音")
        self.assertEqual(len(seen_agy), 1)
        self.assertEqual(seen_agy[0]["conversationId"], "b1b2c3d4-1111-2222-3333-444444444444")


class TestM2HealthAuditTerminalAndHookFixes(unittest.TestCase):
    """Regression tests for M2 health-audit fixes B5 (expect_shell_title) and B6 (PS hook/prompt/WSL/CIM)."""

    def test_win_shim_deliver_text_passes_expect_shell_title_for_explicit_shell_tabs(self) -> None:
        from agent_voice_input.config import Config
        from agent_voice_input.platform_common import ForegroundWindow
        from agent_voice_input.platform_win_shim import (
            WinShimPlatformBase,
            normalize_explicit_windows_shell_title,
        )

        self.assertEqual(normalize_explicit_windows_shell_title("pwsh | C:/repoA"), "pwsh | c:/repoa")
        self.assertEqual(
            normalize_explicit_windows_shell_title(r"[1/2] Administrator: PS C:\repoA"),
            "[1/2] ps c:/repoa",
        )
        self.assertNotEqual(
            normalize_explicit_windows_shell_title(r"[1/2] pwsh | C:\repoA"),
            normalize_explicit_windows_shell_title(r"[2/2] pwsh | C:\repoA"),
        )
        self.assertNotEqual(
            normalize_explicit_windows_shell_title(r"0:0.0 PS C:\repoA"),
            normalize_explicit_windows_shell_title(r"0:0.1 PS C:\repoA"),
        )
        self.assertEqual(normalize_explicit_windows_shell_title("claude · ~/repo [#12345678]"), "")

        captured_reqs: list[dict[str, object]] = []

        class _StubShimPlatform(WinShimPlatformBase):
            def _dispatch_paste_rpc(self, req: dict[str, object], **_kw: object) -> dict[str, object]:
                captured_reqs.append(dict(req))
                if req.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": "WindowsTerminal.exe"}

        plat = _StubShimPlatform(Config())
        for title in ("pwsh | C:/repoA", "pwsh | C:/repoB", "claude · ~/repo [#12345678]"):
            win = ForegroundWindow(8, "WindowsTerminal.exe", title)
            out = plat.deliver_text("hello", seq_id=1, target_hwnd=8, origin_window=win)
            self.assertTrue(out.pasted)

        paste_reqs = [r for r in captured_reqs if r.get("cmd") == "paste"]
        self.assertEqual(len(paste_reqs), 3)
        self.assertEqual(paste_reqs[0].get("expect_shell_title"), "pwsh | c:/repoa")
        self.assertNotIn("expect_session_token", paste_reqs[0])
        self.assertEqual(paste_reqs[1].get("expect_shell_title"), "pwsh | c:/repob")
        self.assertNotEqual(paste_reqs[0], paste_reqs[1])
        self.assertEqual(paste_reqs[2].get("expect_session_token"), "12345678")
        self.assertNotIn("expect_shell_title", paste_reqs[2])

        shim_text = (REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1").read_text(encoding="ascii")
        self.assertIn("Get-NormalizedWindowsShellTitle", shim_text)
        self.assertIn("expect_shell_title", shim_text)

    def test_normalize_terminal_title_for_drift_pure_function(self) -> None:
        from agent_voice_input.platform_common import normalize_terminal_title_for_drift

        # Codex braille spinner animation and stop normalize identically
        self.assertEqual(normalize_terminal_title_for_drift("\u280b repo"), "repo")
        self.assertEqual(normalize_terminal_title_for_drift("\u2819 repo"), "repo")
        self.assertEqual(normalize_terminal_title_for_drift("repo"), "repo")
        self.assertEqual(
            normalize_terminal_title_for_drift("\u280b agent-voice-input"),
            normalize_terminal_title_for_drift("\u2838 agent-voice-input"),
        )

        # Semicircle spinners normalize identically
        for glyph in ("\u25d0", "\u25d1", "\u25d2", "\u25d3"):
            self.assertEqual(normalize_terminal_title_for_drift(f"{glyph} build"), "build")

        # Claude star spinners and leading middot/bullet/asterisk normalize identically
        for title in (
            "\u2733 Claude Code",
            "\u2734 Claude Code",
            "\u2722 Claude Code",
            "\u2736 Claude Code",
            "\u273b Claude Code",
            "\u273d Claude Code",
            "\u00b7 Claude Code",
            "\u2022 Claude Code",
            "\u25cf Claude Code",
            "* Claude Code",
            "\u25cfClaude Code",
            "Claude Code",
        ):
            self.assertEqual(normalize_terminal_title_for_drift(title), "Claude Code", msg=title)

        # Tab/tmux index prefixes preserved while stripping elevation prefixes & spinners + multi-whitespace collapse
        self.assertEqual(normalize_terminal_title_for_drift("[1/2] \u280b zsh"), "[1/2] zsh")
        self.assertEqual(normalize_terminal_title_for_drift("[1/2] \u2819 zsh"), "[1/2] zsh")
        self.assertEqual(normalize_terminal_title_for_drift("[1/2] zsh"), "[1/2] zsh")
        self.assertEqual(normalize_terminal_title_for_drift("Administrator: [1/2] \u280b zsh"), "[1/2] zsh")
        self.assertEqual(normalize_terminal_title_for_drift("[1/2] Administrator: \u280b repo"), "[1/2] repo")
        self.assertEqual(normalize_terminal_title_for_drift("1:2* \u7ba1\u7406\u5458: \u25cf  my   repo  "), "1:2* my repo")
        self.assertEqual(normalize_terminal_title_for_drift("[1/2] 0:0.1 \u280b zsh"), "[1/2] 0:0.1 zsh")
        self.assertEqual(normalize_terminal_title_for_drift("[1/2] \u280b"), "[1/2]")
        self.assertEqual(normalize_terminal_title_for_drift("Administrator: \u280b repo"), "repo")
        self.assertEqual(normalize_terminal_title_for_drift("administrator:   repo"), "repo")
        self.assertEqual(normalize_terminal_title_for_drift("\u7ba1\u7406\u5458: \u25cf repo"), "repo")
        self.assertNotEqual(
            normalize_terminal_title_for_drift("[1/2] zsh"),
            normalize_terminal_title_for_drift("[2/2] zsh"),
        )
        self.assertNotEqual(
            normalize_terminal_title_for_drift('0:0.0 "bash"'),
            normalize_terminal_title_for_drift('0:0.1 "bash"'),
        )
        self.assertEqual(normalize_terminal_title_for_drift("  \u280b   foo \t  bar  "), "foo bar")
        # Non-leading middot / asterisk preserved
        self.assertEqual(normalize_terminal_title_for_drift("claude \u00b7 ~/repo"), "claude \u00b7 ~/repo")
        self.assertEqual(normalize_terminal_title_for_drift("foo * bar"), "foo * bar")
        # Inline transient spinner stripped
        self.assertEqual(normalize_terminal_title_for_drift("codex \u280b repo"), "codex repo")
        # strip_window_title_prefixes remains unchanged for session routing
        self.assertEqual(remote_foreground.strip_window_title_prefixes("[1/2] Administrator: zsh"), "zsh")
        self.assertEqual(remote_foreground.strip_window_title_prefixes('0:0.1 "bash"'), '"bash"')

        # Codex 0.180.0 space-padded bracketed blink status prefixes normalize identically across states
        trunc_body = "Action Required | agent-voice-input | fix-grokbot-kblob-and-blink | 01a2a3b4-56"
        self.assertEqual(len(f"[ . ] {trunc_body}"), 85)
        for blink_title in (
            f"[ . ] {trunc_body}",
            f"[ ! ] {trunc_body}",
            f"[ .. ] {trunc_body}",
            f"[ ... ] {trunc_body}",
            f"[ * ] {trunc_body}",
            f"[ \u00b7 ] {trunc_body}",
            f"[ \u2022 ] {trunc_body}",
            f"Administrator: [ . ] {trunc_body}",
            f"\u280b [ ! ] {trunc_body}",
            f"[ . ] \u2819 {trunc_body}",
            trunc_body,
        ):
            self.assertEqual(
                normalize_terminal_title_for_drift(blink_title),
                trunc_body,
                msg=repr(blink_title),
            )
        self.assertEqual(
            normalize_terminal_title_for_drift(f"[ . ] {trunc_body}"),
            normalize_terminal_title_for_drift(f"[ ! ] {trunc_body}"),
        )
        self.assertEqual(normalize_terminal_title_for_drift("[1/2] [ ! ] \u280b bash"), "[1/2] bash")
        # Bracketed tmux indices [0:1] / [0:1.2] preserved across blink prefix changes (P2-5)
        self.assertEqual(normalize_terminal_title_for_drift("[0:1] [ . ] proj"), "[0:1] proj")
        self.assertEqual(normalize_terminal_title_for_drift("[0:1] [ ! ] proj"), "[0:1] proj")
        self.assertEqual(normalize_terminal_title_for_drift("[0:1.2] [ .. ] proj"), "[0:1.2] proj")
        self.assertNotEqual(
            normalize_terminal_title_for_drift("[0:1] proj"),
            normalize_terminal_title_for_drift("[0:2] proj"),
        )
        # Compact/mixed brackets, pure blink titles, non-ASCII digits/ws MUST be preserved (P1-2, P2-4)
        for keep_title in (
            "[1/2] bash",
            "[0:1] tmux",
            "[tab 2] zsh",
            "[main] repo",
            "[ ] repo",
            "[] repo",
            "[....] repo",
            "[ . ]attached",
            "repo [ . ] notes",
            "[!] prod",
            "[.] prod",
            "[!!] prod",
            "[!*] prod",
            "[ !* ] prod",
            "[ !! ] prod",
            "[ . ]",
            "[ ! ]",
            "[ .. ]",
            "[ * ]",
            "[\uff11/\uff12] [ . ] proj",
            "foo\u001fbar",
            "[ . ]\u00a0proj",
        ):
            self.assertEqual(
                normalize_terminal_title_for_drift(keep_title),
                keep_title,
                msg=repr(keep_title),
            )
        self.assertEqual(normalize_terminal_title_for_drift("Administrator: [ . ]"), "[ . ]")
        # Blink prefix followed ONLY by spinner glyphs must fall back to bracket marker (never "")
        self.assertEqual(normalize_terminal_title_for_drift("[ . ] \u280b"), "[ . ]")
        self.assertEqual(normalize_terminal_title_for_drift("[ ! ] *"), "[ ! ] *")
        self.assertEqual(normalize_terminal_title_for_drift("[ . ] \u280b repo"), "repo")
        self.assertEqual(normalize_terminal_title_for_drift("Administrator: [ . ] \u280b"), "[ . ]")
        self.assertEqual(normalize_terminal_title_for_drift("[ . ] [1/2]"), "[1/2]")
        self.assertEqual(normalize_terminal_title_for_drift("[1/2] [ . ] \u280b"), "[1/2] [ . ]")
        self.assertEqual(normalize_terminal_title_for_drift("[  !  ] prod"), "[ ! ] prod")
        self.assertEqual(normalize_terminal_title_for_drift("foo\r\n  bar"), "foo bar")

        # Empty, whitespace-only, or spinner-only titles return ""
        for empty_like in (
            "",
            "   \t  ",
            "\u280b",
            "\u280b \u2819",
            "\u25d0 \u25d1",
            "\u2733\u2734\u2722\u2736\u273b\u273d",
            "\u00b7 \u2022 \u25cf *",
            "Administrator: \u280b",
            "Administrator: ",
            "\u7ba1\u7406\u5458: ",
        ):
            self.assertEqual(normalize_terminal_title_for_drift(empty_like), "", msg=repr(empty_like))

    def test_win_shim_deliver_text_expect_title_rpc_payload_exclusivity(self) -> None:
        from agent_voice_input.config import Config
        from agent_voice_input.platform_common import ForegroundWindow
        from agent_voice_input.platform_win_shim import WinShimPlatformBase

        captured_reqs: list[dict[str, object]] = []

        class _StubShimPlatform(WinShimPlatformBase):
            def _dispatch_paste_rpc(self, req: dict[str, object], **_kw: object) -> dict[str, object]:
                captured_reqs.append(dict(req))
                if req.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": "WindowsTerminal.exe"}

        plat = _StubShimPlatform(Config())

        # 1. Untagged non-explicit-shell terminal titles -> ONLY expect_title
        for raw_title, want_expect_title in (
            ("\u280b agent-voice-input", "agent-voice-input"),
            ("xhx@PC: ~/repos/app", "xhx@PC: ~/repos/app"),
            ("Ubuntu", "Ubuntu"),
            ("Windows PowerShell", "Windows PowerShell"),
            ("Administrator: \u2733 Claude Code", "Claude Code"),
            ("[1/2] Administrator: \u2733 Claude Code", "[1/2] Claude Code"),
            ("Administrator: [1/2] \u280b zsh", "[1/2] zsh"),
            ("[2/2] zsh", "[2/2] zsh"),
            ('0:0.0 "bash"', '0:0.0 "bash"'),
            ('0:0.1 "bash"', '0:0.1 "bash"'),
            (
                "[ . ] Action Required | agent-voice-input | fix-grokbot-kblob-and-blink | 01a2a3b4-56",
                "Action Required | agent-voice-input | fix-grokbot-kblob-and-blink | 01a2a3b4-56",
            ),
            (
                "[ ! ] Action Required | agent-voice-input | fix-grokbot-kblob-and-blink | 01a2a3b4-56",
                "Action Required | agent-voice-input | fix-grokbot-kblob-and-blink | 01a2a3b4-56",
            ),
            ("[0:1] tmux", "[0:1] tmux"),
            ("[0:1] [ . ] proj", "[0:1] proj"),
            ("[!] prod", "[!] prod"),
            ("[ . ]", "[ . ]"),
            ("[ . ] \u280b", "[ . ]"),
            ("[ ! ] *", "[ ! ] *"),
            ("proj\u00a0", "proj\u00a0"),
            ("\u3000proj\u3000", "\u3000proj\u3000"),
            ("[main] repo", "[main] repo"),
        ):
            captured_reqs.clear()
            out = plat.deliver_text(
                "hello",
                seq_id=1,
                target_hwnd=10,
                origin_window=ForegroundWindow(10, "WindowsTerminal.exe", raw_title),
            )
            self.assertTrue(out.pasted)
            req = captured_reqs[-1]
            self.assertEqual(req.get("expect_title"), want_expect_title, msg=raw_title)
            self.assertNotIn("expect_session_token", req, msg=raw_title)
            self.assertNotIn("expect_shell_title", req, msg=raw_title)

        # 2. Explicit Windows shell title -> ONLY expect_shell_title
        captured_reqs.clear()
        plat.deliver_text(
            "hello",
            seq_id=2,
            target_hwnd=10,
            origin_window=ForegroundWindow(10, "WindowsTerminal.exe", r"pwsh | C:\repoA"),
        )
        req_shell = captured_reqs[-1]
        self.assertEqual(req_shell.get("expect_shell_title"), "pwsh | c:/repoa")
        self.assertNotIn("expect_title", req_shell)
        self.assertNotIn("expect_session_token", req_shell)

        # 3. Tagged session title -> expect_session_token + expect_host_tag ("" for local, host for remote)
        captured_reqs.clear()
        plat.deliver_text(
            "hello",
            seq_id=3,
            target_hwnd=10,
            origin_window=ForegroundWindow(10, "WindowsTerminal.exe", "claude \u00b7 ~/repo [#12345678]"),
        )
        req_tok = captured_reqs[-1]
        self.assertEqual(req_tok.get("expect_session_token"), "12345678")
        self.assertEqual(req_tok.get("expect_host_tag"), "")
        self.assertNotIn("expect_title", req_tok)
        self.assertNotIn("expect_shell_title", req_tok)

        captured_reqs.clear()
        plat.deliver_text(
            "hello",
            seq_id=4,
            target_hwnd=10,
            origin_window=ForegroundWindow(10, "WindowsTerminal.exe", "claude \u00b7 ~/repo [#12345678] [@devbox]"),
        )
        req_remote = captured_reqs[-1]
        self.assertEqual(req_remote.get("expect_session_token"), "12345678")
        self.assertEqual(req_remote.get("expect_host_tag"), "devbox")
        self.assertNotIn("expect_title", req_remote)
        self.assertNotIn("expect_shell_title", req_remote)

        # 3b. R2: Duplicate identical host tag stays valid; empty, unclosed, and trailing-unclosed [@ tags fail closed
        from agent_voice_input.deferred_paste import extract_windows_title_anchor

        self.assertEqual(
            remote_foreground.parse_window_host_tag("codex [#12345678] [@DevBox.] [@devbox]"),
            ("devbox", False, False),
        )
        self.assertEqual(
            extract_windows_title_anchor("codex [#12345678] [@DevBox.] [@devbox]"),
            ("tok", ("12345678", "devbox", "codex")),
        )
        for bad_title, exp_ambig in (
            ("codex [#12345678] [@]", False),
            ("codex [#12345678] [@devbox", False),
            ("codex [#12345678] [@devbox] [@trunc", True),
        ):
            self.assertEqual(
                remote_foreground.parse_window_host_tag(bad_title),
                (None, exp_ambig, True),
                msg=bad_title,
            )
            self.assertIsNone(extract_windows_title_anchor(bad_title), msg=bad_title)
            rf_bad = remote_foreground.detect_remote_foreground(bad_title, window_process="WindowsTerminal.exe")
            self.assertTrue(rf_bad.is_remote, msg=bad_title)
            self.assertTrue(rf_bad.ambiguous_host, msg=bad_title)
            captured_reqs.clear()
            plat.deliver_text(
                "hello",
                seq_id=41,
                target_hwnd=10,
                origin_window=ForegroundWindow(10, "WindowsTerminal.exe", bad_title),
            )
            req_bad = captured_reqs[-1]
            self.assertEqual(req_bad.get("expect_host_tag"), "__ambiguous__", msg=bad_title)
            self.assertNotIn("expect_session_token", req_bad, msg=bad_title)

        # Verify win_shim.ps1 Get-TitleHostTag & self-check enforce identical R2 fail-closed rules
        ps1_r2 = (REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1").read_text(encoding="ascii")
        host_fn_block = ps1_r2.split("function Get-TitleHostTag([string]$title) {", 1)[1].split("function Test-WinPasteTargetMatch(", 1)[0]
        self.assertIn(r"[regex]::Matches($title, '\[@')", host_fn_block)
        self.assertIn(r"\G\[@([A-Za-z0-9_][A-Za-z0-9._-]{0,63})\](?=$|[^0-9A-Za-z_])", host_fn_block)
        for snippet in (
            'Get-TitleHostTag "codex [#a1b2c3d4] [@]"',
            'Get-TitleHostTag "codex [#a1b2c3d4] [@devbox"',
            'Get-TitleHostTag "codex [#a1b2c3d4] [@devbox] [@trunc"',
            'Get-TitleHostTag "codex [#a1b2c3d4] [@DevBox.] [@devbox]"',
        ):
            self.assertIn(snippet, ps1_r2)

        # 4. Non-terminal GUI windows & spinner-only/empty terminal titles -> NO expect_title
        for proc, title in (
            ("notepad.exe", "*Untitled - Notepad"),
            ("chrome.exe", "GitHub - Pull Requests"),
            ("WindowsTerminal.exe", "\u280b \u2819"),
            ("WindowsTerminal.exe", "   "),
        ):
            captured_reqs.clear()
            plat.deliver_text(
                "hello",
                seq_id=4,
                target_hwnd=20,
                origin_window=ForegroundWindow(20, proc, title),
            )
            req_none = captured_reqs[-1]
            self.assertNotIn("expect_title", req_none, msg=(proc, title))
            self.assertNotIn("expect_shell_title", req_none, msg=(proc, title))
            self.assertNotIn("expect_session_token", req_none, msg=(proc, title))

    def test_win_shim_ps1_expect_title_parity_and_recheck_guards(self) -> None:
        from agent_voice_input.config import Config
        from agent_voice_input.platform_common import ForegroundWindow, normalize_terminal_title_for_drift
        from agent_voice_input.platform_win_shim import WinShimPlatformBase

        ps1_path = REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1"
        ps1_raw = ps1_path.read_bytes()
        self.assertFalse(ps1_raw.startswith(b"\xef\xbb\xbf"))
        ps1_text = ps1_raw.decode("ascii")

        # 1. Verify exact regex parity between win_shim.ps1 Get-NormalizedTerminalTitle and Python
        fn_start = ps1_text.index("function Get-NormalizedTerminalTitle([string]$title) {")
        fn_end = ps1_text.index("\ntry {", fn_start)
        fn_body = ps1_text[fn_start:fn_end]
        ps_idx_pat = r"^(\[[0-9]+/[0-9]+\]|\[[0-9]+:[0-9]+(?:\.[0-9]+)?\*?\]|[0-9]+:[0-9]+(?:\.[0-9]+)?\*?)(?:[ \t\r\n\x0b\x0c]+|$)"
        ps_elev_pat = r"(?i)^(?:Administrator:(?:[ \t\r\n\x0b\x0c]+|$)|\u7ba1\u7406\u5458:[ \t\r\n\x0b\x0c]*)"
        ps_blink_pat = r"^\[ (?:!|\.{1,3}|[\u00b7\u2022*]) \][ \t\r\n\x0b\x0c]+"
        ps_spin_prefix_pat = r"^[\u2800-\u28ff\u25d0-\u25d3\u2733\u2734\u2722\u2736\u273b\u273d\u00b7\u2022\u25cf* \t\r\n\x0b\x0c]+"
        ps_spin_inline_pat = r"[\u2800-\u28ff\u25d0-\u25d3\u2733\u2734\u2722\u2736\u273b\u273d]+[ \t\r\n\x0b\x0c]*"
        for pat in (ps_idx_pat, ps_elev_pat, ps_blink_pat, ps_spin_prefix_pat, ps_spin_inline_pat):
            self.assertIn(pat, fn_body)

        ws_chars = " \t\r\n\x0b\x0c"
        idx_re = re.compile(ps_idx_pat)
        elev_re = re.compile(r"^(?:Administrator:(?:[ \t\r\n\x0b\x0c]+|$)|\u7ba1\u7406\u5458:[ \t\r\n\x0b\x0c]*)", re.IGNORECASE)
        blink_re = re.compile(ps_blink_pat)
        spin_pre_re = re.compile(ps_spin_prefix_pat)
        spin_in_re = re.compile(ps_spin_inline_pat)
        ws_re = re.compile(r"[ \t\r\n\x0b\x0c]+")

        def _eval_ps_norm_title(title: str) -> str:
            body = (title or "").strip(ws_chars)
            if not body:
                return ""
            preserved: list[str] = []
            blink_fallback: str | None = None
            while body:
                m_idx = idx_re.match(body)
                if m_idx is not None:
                    preserved.append(m_idx.group(1))
                    blink_fallback = None
                    body = body[m_idx.end():].strip(ws_chars)
                    continue
                nxt = elev_re.sub("", body).strip(ws_chars)
                if nxt != body:
                    body = nxt
                    continue
                nxt = blink_re.sub("", body).strip(ws_chars)
                if nxt != body and nxt:
                    if blink_fallback is None:
                        blink_fallback = body
                    body = nxt
                    continue
                nxt = spin_pre_re.sub("", body).strip(ws_chars)
                if nxt != body:
                    body = nxt
                    continue
                break
            body = spin_in_re.sub("", body)
            body = ws_re.sub(" ", body).strip(ws_chars)
            if not body and blink_fallback is not None:
                body = spin_in_re.sub("", blink_fallback)
                body = ws_re.sub(" ", body).strip(ws_chars)
            if preserved:
                return f"{' '.join(preserved)} {body}" if body else " ".join(preserved)
            return body

        parity_samples = (
            "",
            "   ",
            "\u280b repo",
            "\u2819 repo",
            "repo",
            "\u25d0   build   task  ",
            "\u2733 Claude Code",
            "\u00b7 Claude Code",
            "[1/2] \u280b zsh",
            "[1/2] \u2819 zsh",
            "[1/2] zsh",
            "[2/2] zsh",
            "Administrator: [1/2] \u280b zsh",
            "[1/2] Administrator: \u280b repo",
            '0:0.0 "bash"',
            '0:0.1 "bash"',
            '0:0.0 \u280b "bash"',
            "[1/2] 0:0.1 \u280b zsh",
            "[1/2] \u280b",
            "1:2* \u7ba1\u7406\u5458: \u25cf repo",
            "Administrator: \u280b repo",
            "\u7ba1\u7406\u5458: \u25cf repo",
            "[ . ] Action Required | proj | title | 01a2a3",
            "[ ! ] Action Required | proj | title | 01a2a3",
            "[ .. ] Action Required | proj | title | 01a2a3",
            "[ ... ] Action Required | proj | title | 01a2a3",
            "[ * ] Action Required | proj | title | 01a2a3",
            "[ \u00b7 ] Action Required | proj | title | 01a2a3",
            "[ \u2022 ] Action Required | proj | title | 01a2a3",
            "[1/2] [ ! ] \u280b bash",
            "[0:1] [ . ] proj",
            "[0:1] [ ! ] proj",
            "[0:1.2] [ .. ] proj",
            "Administrator: [ . ] Action Required",
            "\u280b [ ! ] repo",
            "[ . ]",
            "[ ! ]",
            "[ . ] \u280b",
            "[ ! ] *",
            "[ . ] \u280b repo",
            "[ . ] [1/2]",
            "[1/2] [ . ] \u280b",
            "[  !  ] prod",
            "proj\u00a0",
            "\u3000proj\u3000",
            "[!] prod",
            "[!!] prod",
            "[!*] prod",
            "[ !* ] prod",
            "[0:1] tmux",
            "[tab 2] zsh",
            "[main] repo",
            "[ ] repo",
            "[....] repo",
            "[\uff11/\uff12] [ . ] proj",
            "foo\u001fbar",
            "[ . ]\u00a0proj",
            "\u00a0",
            "foo\r\n  bar",
            "xhx@PC: ~/repos/agent-voice-input",
            "Ubuntu",
            "Windows PowerShell",
            "claude \u00b7 ~/repo [#12345678]",
            "  \u280b \u25d1 \u2734  ",
            "Administrator: \u280b",
            "Administrator: ",
            "\u7ba1\u7406\u5458: ",
        )
        for sample in parity_samples:
            self.assertEqual(
                _eval_ps_norm_title(sample),
                normalize_terminal_title_for_drift(sample),
                msg=repr(sample),
            )

        # 2. Verify win_shim.ps1 paste block wires $expectTitle into both $winMatch and $winMatch2 via Test-WinPasteTargetMatch
        paste_start = ps1_text.index('} elseif ($op -eq "paste") {')
        paste_end = ps1_text.index('} elseif ($op -eq "rec_start") {', paste_start)
        paste_body = ps1_text[paste_start:paste_end]
        self.assertIn('if ($expectTitle -ne "" -and (Get-NormalizedTerminalTitle $curTitle) -cne $expectTitle) { return $false }', ps1_text)
        self.assertIn("$expectTitle = if ($null -ne $cmdObj.expect_title)", paste_body)
        self.assertIn("$winMatch = Test-WinPasteTargetMatch ", paste_body)
        self.assertIn("$winMatch2 = Test-WinPasteTargetMatch ", paste_body)
        self.assertLess(paste_body.index("$winMatch2 ="), paste_body.index("SendPasteChord"))

        # 3. Behavioral simulation of win_shim.ps1 first check ($winMatch) & second check ($winMatch2),
        #    including transient clipboard ownership check on rollback (real PS 5.1 paste branch is also
        #    executed directly in TestNativeWindowsRealTerminalHooksAndWin32)
        fg_sequence: list[tuple[int, str, str]] = []
        events: list[str] = []
        clip_state: dict[str, object] = {"text": "prior_clip", "owned_transient": False, "user_copy_on_r2": None}

        class _SimWinShimPastePlatform(WinShimPlatformBase):
            def _dispatch_paste_rpc(self, req: dict[str, object], **_kw: object) -> dict[str, object]:
                if req.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                txt = str(req.get("text") or "")
                fb_txt = str(req.get("fallback_text") or txt)
                thwnd = int(req.get("target_hwnd") or 0)
                exp_proc = str(req.get("expect_process") or "").lower()
                exp_title = str(req.get("expect_title") or "").strip()

                h1, p1, t1 = fg_sequence.pop(0)
                p1_norm = re.sub(r"\.exe$", "", p1, flags=re.IGNORECASE).lower()
                cur_t1 = _eval_ps_norm_title(t1) if exp_title else ""
                win_match1 = (
                    (thwnd <= 0 or h1 == thwnd)
                    and (not exp_proc or p1_norm == exp_proc)
                    and not (bool(exp_title) and cur_t1 != exp_title)
                )
                if not win_match1 or bool(req.get("force_clipboard_only")):
                    events.append("winMatch1_blocked")
                    clip_state["text"] = fb_txt
                    clip_state["owned_transient"] = False
                    return {"ok": True, "pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": p1}

                events.append("transient_written")
                clip_state["text"] = txt
                clip_state["owned_transient"] = True
                if clip_state["user_copy_on_r2"] is not None:
                    clip_state["text"] = clip_state["user_copy_on_r2"]
                    clip_state["owned_transient"] = False
                h2, p2, t2 = fg_sequence.pop(0) if fg_sequence else (h1, p1, t1)
                p2_norm = re.sub(r"\.exe$", "", p2, flags=re.IGNORECASE).lower()
                cur_t2 = _eval_ps_norm_title(t2) if exp_title else ""
                win_match2 = (
                    (thwnd <= 0 or h2 == thwnd)
                    and (not exp_proc or p2_norm == exp_proc)
                    and not (bool(exp_title) and cur_t2 != exp_title)
                )
                if not win_match2:
                    events.append("winMatch2_blocked")
                    if not clip_state["owned_transient"]:
                        events.append("rollback_aborted_clipboard_changed")
                        return {"ok": True, "pasted": False, "clipboard": False, "reason": "clipboard_changed", "fg_process": p2}
                    clip_state["text"] = fb_txt
                    clip_state["owned_transient"] = False
                    return {"ok": True, "pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": p2}

                events.append("send_paste_chord")
                return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": p2}

        plat = _SimWinShimPastePlatform(Config())

        # Case A: Same tab, only spinner glyph animates/stops -> allowed
        for orig_t, t_check1, t_check2 in (
            ("\u280b agent-voice-input", "\u2819 agent-voice-input", "agent-voice-input"),
            ("\u2733 Claude Code", "\u00b7 Claude Code", "Claude Code"),
            ("[1/2] \u280b zsh", "[1/2] \u2819 zsh", "Administrator: [1/2] zsh"),
            ('0:0.0 \u280b "bash"', '0:0.0 \u2819 "bash"', '0:0.0 "bash"'),
        ):
            events.clear()
            clip_state.update({"text": "prior_clip", "owned_transient": False, "user_copy_on_r2": None})
            fg_sequence[:] = [(500, "WindowsTerminal.exe", t_check1), (500, "WindowsTerminal.exe", t_check2)]
            out = plat.deliver_text(
                "same tab text",
                seq_id=1,
                target_hwnd=500,
                origin_window=ForegroundWindow(500, "WindowsTerminal.exe", orig_t),
            )
            self.assertTrue(out.pasted, msg=(orig_t, t_check1, t_check2))
            self.assertEqual(out.reason, "ok")
            self.assertEqual(events, ["transient_written", "send_paste_chord"])

        # Case B: Same hwnd tab/pane switch caught at $winMatch
        for orig_t, switched_t in (
            ("\u280b agent-voice-input", "xhx@PC: ~/repos/other"),
            ("xhx@PC: ~/repos/app", "claude \u00b7 ~/repo [#12345678]"),
            ("[1/2] zsh", "[2/2] zsh"),
            ('0:0.0 "bash"', '0:0.1 "bash"'),
            ("Ubuntu", ""),
            ("Ubuntu", "\u280b"),
        ):
            events.clear()
            clip_state.update({"text": "prior_clip", "owned_transient": False, "user_copy_on_r2": None})
            fg_sequence[:] = [(500, "WindowsTerminal.exe", switched_t)]
            out = plat.deliver_text(
                "blocked text",
                seq_id=2,
                target_hwnd=500,
                origin_window=ForegroundWindow(500, "WindowsTerminal.exe", orig_t),
            )
            self.assertFalse(out.pasted, msg=(orig_t, switched_t))
            self.assertTrue(out.clipboard)
            self.assertEqual(out.reason, "focus_changed")
            self.assertEqual(events, ["winMatch1_blocked"])
            self.assertEqual(clip_state["text"], "blocked text")

        # Case C: Same hwnd tab/pane switch AFTER transient write -> caught at $winMatch2 (owned transient -> persistent)
        for orig_t, t_check1, t_check2 in (
            ("\u280b agent-voice-input", "\u2819 agent-voice-input", "xhx@PC: ~/repos/other"),
            ("[1/2] \u280b zsh", "[1/2] \u2819 zsh", "[2/2] zsh"),
            ('0:0.0 "bash"', '0:0.0 "bash"', '0:0.1 "bash"'),
        ):
            events.clear()
            clip_state.update({"text": "prior_clip", "owned_transient": False, "user_copy_on_r2": None})
            fg_sequence[:] = [
                (500, "WindowsTerminal.exe", t_check1),
                (500, "WindowsTerminal.exe", t_check2),
            ]
            out_r2 = plat.deliver_text(
                "race text",
                seq_id=3,
                target_hwnd=500,
                origin_window=ForegroundWindow(500, "WindowsTerminal.exe", orig_t),
            )
            self.assertFalse(out_r2.pasted, msg=(orig_t, t_check2))
            self.assertTrue(out_r2.clipboard)
            self.assertEqual(out_r2.reason, "focus_changed")
            self.assertEqual(events, ["transient_written", "winMatch2_blocked"])
            self.assertEqual(clip_state["text"], "race text")

        # Case D: $winMatch2 tab switch + user copied new text after transient write -> clipboard_changed, never overwrite
        events.clear()
        clip_state.update({"text": "prior_clip", "owned_transient": False, "user_copy_on_r2": "user_fresh_copy"})
        fg_sequence[:] = [
            (500, "WindowsTerminal.exe", "[1/2] zsh"),
            (500, "WindowsTerminal.exe", "[2/2] zsh"),
        ]
        out_r2_chg = plat.deliver_text(
            "race text",
            seq_id=4,
            target_hwnd=500,
            origin_window=ForegroundWindow(500, "WindowsTerminal.exe", "[1/2] zsh"),
        )
        self.assertFalse(out_r2_chg.pasted)
        self.assertFalse(out_r2_chg.clipboard)
        self.assertEqual(out_r2_chg.reason, "clipboard_changed")
        self.assertEqual(events, ["transient_written", "winMatch2_blocked", "rollback_aborted_clipboard_changed"])
        self.assertEqual(clip_state["text"], "user_fresh_copy")

    def test_s1_unified_terminal_title_drift_truth_table(self) -> None:
        from agent_voice_input import platform_common

        self.assertEqual(
            platform_common.normalize_title_for_drift("[1/2] Administrator: \u280b foo * bar"),
            platform_common.normalize_terminal_title_for_drift("[1/2] Administrator: \u280b foo * bar"),
        )
        self.assertEqual(
            platform_common.normalize_title_for_drift("[1/2] Administrator: \u280b foo * bar"),
            "[1/2] foo * bar",
        )
        # Origin without valid identity -> False (never false-block untitled terminals)
        for empty_orig in ("", "   ", "\u280b", "Administrator: \u280b"):
            self.assertFalse(platform_common.is_terminal_title_drifted(empty_orig, "anything"))
            self.assertFalse(platform_common.is_terminal_title_drifted(empty_orig, "", current_token="a1b2c3d4"))
        # Token takes precedence over title text; loss/mismatch fails closed
        self.assertFalse(
            platform_common.is_terminal_title_drifted(
                "claude · a [#a1b2c3d4]", "claude · b · running [#A1B2C3D4]",
                origin_token="a1b2c3d4", current_token="A1B2C3D4",
            )
        )
        self.assertTrue(
            platform_common.is_terminal_title_drifted(
                "claude · a [#a1b2c3d4]", "claude · a [#deadbeef]",
                origin_token="a1b2c3d4", current_token="deadbeef",
            )
        )
        self.assertTrue(
            platform_common.is_terminal_title_drifted(
                "claude · a [#a1b2c3d4]", "", origin_token="a1b2c3d4", current_token="",
            )
        )
        # Normalized title without origin token: empty/spinner/token-appeared fails closed
        self.assertFalse(platform_common.is_terminal_title_drifted("\u280b Claude Code", "\u2819 Claude Code"))
        self.assertFalse(platform_common.is_terminal_title_drifted("[1/2] \u280b", "[1/2] \u2819"))
        self.assertTrue(platform_common.is_terminal_title_drifted("[1/2] \u280b", "[2/2] \u280b"))
        self.assertTrue(platform_common.is_terminal_title_drifted("\u280b Claude Code", ""))
        self.assertTrue(platform_common.is_terminal_title_drifted("\u280b Claude Code", "\u2819"))
        self.assertTrue(
            platform_common.is_terminal_title_drifted(
                "Claude Code", "Claude Code [#a1b2c3d4]", origin_token="", current_token="a1b2c3d4",
            )
        )

    def test_w2_dedicated_ssh_clients_attach_title_guards_without_mutating_windows_terminals(self) -> None:
        from agent_voice_input.app_scope import WINDOWS_TERMINALS
        from agent_voice_input.config import Config
        from agent_voice_input.platform_common import ForegroundWindow
        from agent_voice_input.platform_win_shim import WinShimPlatformBase

        captured_reqs: list[dict[str, object]] = []

        class _StubShimPlatform(WinShimPlatformBase):
            def _dispatch_paste_rpc(self, req: dict[str, object], **_kw: object) -> dict[str, object]:
                captured_reqs.append(dict(req))
                if req.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": str(req.get("expect_process") or "")}

        plat = _StubShimPlatform(Config())
        for proc in (
            "MobaXterm.exe",
            "WindTerm.exe",
            "SecureCRT.exe",
            "Xshell.exe",
            "Termius.exe",
            "FinalShell.exe",
            "electerm.exe",
            "RoyalTS.exe",
            "RoyalTS64.exe",
        ):
            self.assertNotIn(proc[:-4].lower(), WINDOWS_TERMINALS)
            captured_reqs.clear()
            out = plat.deliver_text(
                "hello",
                seq_id=10,
                target_hwnd=77,
                origin_window=ForegroundWindow(77, proc, "\u280b ubuntu@prod-a: ~/app"),
            )
            self.assertTrue(out.pasted, msg=proc)
            req = captured_reqs[-1]
            self.assertIs(req.get("expect_terminal"), False, msg=proc)
            self.assertEqual(req.get("expect_title"), "ubuntu@prod-a: ~/app", msg=proc)
            self.assertNotIn("expect_desktop_title", req, msg=proc)

        # Tagged SSH tab uses expect_session_token; explicit shell tab uses expect_shell_title
        captured_reqs.clear()
        plat.deliver_text(
            "hello",
            seq_id=11,
            target_hwnd=77,
            origin_window=ForegroundWindow(77, "MobaXterm.exe", "claude \u00b7 ~/repo [#a1b2c3d4]"),
        )
        self.assertEqual(captured_reqs[-1].get("expect_session_token"), "a1b2c3d4")
        self.assertNotIn("expect_title", captured_reqs[-1])

    def test_w3_desktop_ai_expect_desktop_title_gating_and_ps1_recheck(self) -> None:
        from agent_voice_input.config import Config
        from agent_voice_input.platform_common import ForegroundWindow
        from agent_voice_input.platform_win_shim import WinShimPlatformBase

        captured_reqs: list[dict[str, object]] = []
        fg_replies: list[ForegroundWindow] = []

        class _StubDesktopShimPlatform(WinShimPlatformBase):
            def _query_paste_foreground_window(self, *, deadline: float | None = None) -> ForegroundWindow:
                del deadline
                return fg_replies.pop(0)

            def _dispatch_paste_rpc(self, req: dict[str, object], **_kw: object) -> dict[str, object]:
                captured_reqs.append(dict(req))
                if req.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": "Claude.exe"}

        plat = _StubDesktopShimPlatform(Config())
        orig_claude = ForegroundWindow(90, "Claude.exe", "* Project Alpha - Claude")

        # 1) Verified same desktop window/process with non-empty title -> sends exact expect_desktop_title
        fg_replies[:] = [orig_claude, orig_claude]
        captured_reqs.clear()
        out_ok = plat.deliver_text(
            "hello",
            seq_id=1,
            target_hwnd=90,
            origin_window=orig_claude,
            same_window_verifier=lambda _w: True,
        )
        self.assertTrue(out_ok.pasted)
        req_ok = captured_reqs[-1]
        self.assertEqual(req_ok.get("expect_desktop_title"), "* Project Alpha - Claude")
        self.assertNotIn("expect_title", req_ok)
        self.assertNotIn("expect_shell_title", req_ok)
        self.assertNotIn("expect_session_token", req_ok)

        # 2) No same_window_verifier (e.g. unpromoted "New chat") -> omits expect_desktop_title
        captured_reqs.clear()
        plat.deliver_text("hello", seq_id=2, target_hwnd=90, origin_window=orig_claude)
        self.assertNotIn("expect_desktop_title", captured_reqs[-1])

        # 3) Verifier returns True for switched-away window (daemon_pipeline cross-window passthrough) -> omits expect_desktop_title
        other_win = ForegroundWindow(99, "notepad.exe", "Other Notes")
        fg_replies[:] = [other_win, other_win]
        captured_reqs.clear()
        plat.deliver_text(
            "hello",
            seq_id=3,
            target_hwnd=90,
            origin_window=orig_claude,
            same_window_verifier=lambda _w: True,
        )
        self.assertNotIn("expect_desktop_title", captured_reqs[-1])

        # 4) Empty post_fg title -> omits expect_desktop_title
        empty_claude = ForegroundWindow(90, "Claude.exe", "   ")
        fg_replies[:] = [empty_claude, empty_claude]
        captured_reqs.clear()
        plat.deliver_text(
            "hello",
            seq_id=4,
            target_hwnd=90,
            origin_window=orig_claude,
            same_window_verifier=lambda _w: True,
        )
        self.assertNotIn("expect_desktop_title", captured_reqs[-1])

        # 5) Verify win_shim.ps1 wires $expectDesktopTitle into both $winMatch and $winMatch2 via Test-WinPasteTargetMatch
        ps1_text = (REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1").read_text(encoding="ascii")
        paste_start = ps1_text.index('} elseif ($op -eq "paste") {')
        paste_end = ps1_text.index('} elseif ($op -eq "rec_start") {', paste_start)
        paste_body = ps1_text[paste_start:paste_end]
        self.assertIn('if ($expectDesktopTitle -ne "" -and ([string]$curTitle).Trim($asciiWs) -cne $expectDesktopTitle) { return $false }', ps1_text)
        self.assertIn("$expectDesktopTitle = if ($null -ne $cmdObj.expect_desktop_title)", paste_body)
        self.assertIn("$winMatch = Test-WinPasteTargetMatch ", paste_body)
        self.assertIn("$winMatch2 = Test-WinPasteTargetMatch ", paste_body)

    def test_powershell_prompt_preserves_status_and_non_windows_rejects_powershell_cli(self) -> None:
        prompt_text = (REPO_ROOT / "integrations" / "powershell" / "voice-prompt.ps1").read_text(encoding="ascii")
        self.assertIn("$__aviPrevOk = $?", prompt_text)
        self.assertIn("LASTEXITCODE", prompt_text)
        self.assertIn("$__aviPrevExit", prompt_text)

        with tempfile.TemporaryDirectory(prefix="avi-m2-nonwin-ps-") as td:
            home = Path(td) / "home"
            home.mkdir()
            for non_win_plat in ("darwin", "linux", "wsl"):
                acts = integrate_mod.apply_integrations(
                    "powershell",
                    home_dir=home,
                    cache_dir=Path(td) / "cache",
                    platform=non_win_plat,
                    which_fn=lambda _: None,
                )
                self.assertEqual(len(acts), 1)
                self.assertEqual(acts[0].action, "error")
                self.assertIn("only supported on native Windows", acts[0].detail)
                statuses = integrate_mod.inspect_integrations(
                    home_dir=home,
                    platform=non_win_plat,
                    targets=("powershell",),
                    which_fn=lambda _: None,
                )
                self.assertEqual(len(statuses), 1)
                self.assertIn("only supported on native Windows", statuses[0].error)
            self.assertFalse((home / "Documents").exists())

    def test_effective_is_wsl_false_when_windows_mocked_and_remote_foreground_non_win_host_tag(self) -> None:
        from agent_voice_input import workspace_ctx

        # Even if host is real WSL2 (_HOST_IS_WSL=True), mocked Windows must return False
        with (
            mock.patch.object(workspace_ctx, "_HOST_IS_WSL", True),
            mock.patch.object(_os_compat, "is_windows", return_value=True),
        ):
            self.assertFalse(workspace_ctx._effective_is_wsl())
            self.assertFalse(session_registry._effective_is_wsl())

        # Non-Windows host must NOT suppress [@build] in `pwsh | ~/project [@build]`
        rf_mac = remote_foreground.detect_remote_foreground("pwsh | ~/project [@build]", is_macos=True)
        self.assertTrue(rf_mac.is_remote)
        self.assertEqual(rf_mac.host_candidate, "build")

        # Standalone trailing [@build] is remote even with WindowsTerminal.exe, while path-embedded [@prodbox] is local
        rf_trail = remote_foreground.detect_remote_foreground(
            "pwsh | ~/project [@build]", window_process="WindowsTerminal.exe"
        )
        self.assertTrue(rf_trail.is_remote)
        self.assertEqual(rf_trail.host_candidate, "build")
        rf_path = remote_foreground.detect_remote_foreground(
            "pwsh | C:/work/[@prodbox]", window_process="WindowsTerminal.exe"
        )
        self.assertFalse(rf_path.is_remote)

        # pane_title_override being a local shell prompt must NOT mask outer window_title [@remote]
        rf_pane = remote_foreground.detect_remote_foreground(
            window_title="Terminal [@prodbox]",
            window_process="WindowsTerminal.exe",
            pane_title_override="pwsh | C:/work/app",
        )
        self.assertTrue(rf_pane.is_remote)
        self.assertEqual(rf_pane.host_candidate, "prodbox")

    def test_cli_common_integrate_tip_retains_kernel_wsl_fallback_and_batch_cim_fast_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2-cim-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            (home / ".claude").mkdir(parents=True)
            # 1) cli_common falls back to platform_wsl.is_wsl() when WSL env vars are absent on Linux
            seen_plats: list[str] = []
            with (
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch(
                    "agent_voice_input.integrate.inspect_integrations",
                    side_effect=lambda **kw: (seen_plats.append(str(kw.get("platform") or "")), [])[1],
                ),
            ):
                cli_common._format_integrate_tip_lines(
                    {"HOME": str(home), "PATH": ""},
                    home_dir=home,
                    platform_name="linux",
                    which_fn=lambda _: None,
                )
            self.assertEqual(seen_plats, ["wsl"])

            # 2) read_windows_process_cmdlines queries multiple PIDs in ONE single CIM call
            fake_sys = root / "WinSys"
            ps_exe = fake_sys / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            ps_exe.parent.mkdir(parents=True)
            ps_exe.write_bytes(b"")
            run_calls: list[list[str]] = []

            def _fake_subproc(cmd: list[str], **_kw: object) -> SimpleNamespace:
                run_calls.append(cmd)
                payload = json.dumps([
                    {"pid": 101, "cmd": 'node.exe "C:\\tools\\wrapper.js"'},
                    {"pid": 102, "cmd": 'node.exe "C:\\npm\\claude\\cli.js" --resume'},
                ])
                return SimpleNamespace(returncode=0, stdout=payload, stderr="")

            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                res = _os_compat.read_windows_process_cmdlines(
                    [101, 102],
                    env={"SystemRoot": str(fake_sys)},
                    subprocess_run=_fake_subproc,
                )
            self.assertEqual(len(run_calls), 1)
            self.assertIn("ProcessId=101 OR ProcessId=102", run_calls[0][-1])
            self.assertEqual(res[102], ["node.exe", r"C:\npm\claude\cli.js", "--resume"])

            # 3) session_title.update_claude_session skips CIM on repeat prompt when live trusted registry matches (pid, pid_created_at)
            sid = "12345678-1111-2222-3333-444444444444"
            tp = home / ".claude" / "projects" / "p" / f"{sid}.jsonl"
            _write_claude_jsonl(tp, sid, str(home / "repo"))
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(
                    _os_compat,
                    "_win32_create_private_file_fd",
                    side_effect=_mock_win32_create_private_file_fd(),
                ),
                mock.patch.object(_os_compat, "iter_windows_ancestor_chain", return_value=[(200, "pwsh.exe"), (102, "claude.exe")]),
                mock.patch.object(_os_compat, "get_windows_process_creation_time", return_value=987654321),
                mock.patch.object(_os_compat, "read_windows_process_cmdline", return_value=["claude.exe"]) as mock_cim,
                mock.patch.object(session_title, "write_osc2"),
            ):
                ok1 = session_title.update_claude_session(
                    {"session_id": sid, "cwd": str(home / "repo"), "transcript_path": str(tp)},
                    home=home,
                    runtime_dir=rt,
                    start_pid=200,
                    env=_make_win_env(home),
                )
                self.assertTrue(ok1)
                self.assertEqual(mock_cim.call_count, 1)

                # Second prompt from the exact same live ancestor (102, 987654321): ZERO additional CIM calls!
                ok2 = session_title.update_claude_session(
                    {"session_id": sid, "cwd": str(home / "repo"), "transcript_path": str(tp)},
                    home=home,
                    runtime_dir=rt,
                    start_pid=200,
                    env=_make_win_env(home),
                )
                self.assertTrue(ok2)
                self.assertEqual(mock_cim.call_count, 1)


@unittest.skipUnless(os.name == "nt", "requires native Windows PowerShell and Win32 APIs")
class TestNativeWindowsRealTerminalHooksAndWin32(unittest.TestCase):
    """Real native Windows execution tests for PowerShell 5.1/7+ hooks, Win32 ctypes/CIM, and title parsing."""

    def _available_powershell_exes(self) -> list[str]:
        sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
        ps51 = shutil.which("powershell.exe") or os.path.join(
            sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
        )
        self.assertTrue(os.path.isfile(ps51), f"Windows PowerShell 5.1 not found: {ps51}")
        exes = [ps51]
        pwsh = shutil.which("pwsh.exe")
        if pwsh and os.path.isfile(pwsh) and os.path.normcase(pwsh) != os.path.normcase(ps51):
            exes.append(pwsh)
        return exes

    def test_native_windows_voice_prompt_ps1_strict_mode_reload_status_and_unc(self) -> None:
        prompt_script = REPO_ROOT / "integrations" / "powershell" / "voice-prompt.ps1"
        prompt_src = prompt_script.read_text(encoding="ascii")
        # Extract the exact title-computation block from voice-prompt.ps1 so UNC/home/truncation run unmodified
        start_m = prompt_src.index("if ($loc -match '^[/\\\\]{2}') {")
        end_m = prompt_src.index("$esc = [char]27", start_m)
        title_calc_block = prompt_src[start_m:end_m]

        for ps_exe in self._available_powershell_exes():
            with self.subTest(ps_exe=ps_exe), tempfile.TemporaryDirectory(prefix="avi-win-prompt-") as td:
                harness = Path(td) / "test_prompt.ps1"
                harness.write_text(
                    "\n".join(
                        [
                            "param([string]$PromptPath)",
                            "Set-StrictMode -Version Latest",
                            "$ErrorActionPreference = 'Stop'",
                            "function global:prompt { \"ORIG|$?|$global:LASTEXITCODE\" }",
                            ". $PromptPath",
                            "$origAfterFirst = $global:__AviOrigPromptFn.ToString()",
                            ". $PromptPath",
                            "$origAfterSecond = $global:__AviOrigPromptFn.ToString()",
                            "if ($origAfterFirst -ne $origAfterSecond) { throw 'repeated dot-source wrapped prompt twice' }",
                            "if ($origAfterFirst -match '__AviWriteOsc2Title') { throw 'orig prompt recursively captured wrapper' }",
                            "$global:LASTEXITCODE = 42",
                            "$null = Write-Output 'ok'",
                            "$outOk = prompt",
                            "$exitAfterOk = $global:LASTEXITCODE",
                            "$global:LASTEXITCODE = 7",
                            "Write-Error 'synthetic-fail' -ErrorAction SilentlyContinue",
                            "$outFail = prompt",
                            "$exitAfterFail = $global:LASTEXITCODE",
                            "# Also verify default prompt branch when no prior prompt exists",
                            "Remove-Item Function:\\prompt -ErrorAction SilentlyContinue",
                            ". $PromptPath",
                            "$outDefault = prompt",
                            "# Exercise exact voice-prompt.ps1 title formatting logic for UNC, home subdir, >64 char & control chars",
                            "$env:USERPROFILE = 'C:\\Users\\AviTester'",
                            "function Test-Title([string]$loc) {",
                            "    $title = ''",
                            title_calc_block,
                            "    return $title",
                            "}",
                            "$longPath = 'C:\\work\\' + ('a' * 60) + '\\leafdir'",
                            "$res = [ordered]@{",
                            "    out_ok = $outOk",
                            "    exit_ok = $exitAfterOk",
                            "    out_fail = $outFail",
                            "    exit_fail = $exitAfterFail",
                            "    default_has_ps = ($outDefault -like 'PS *')",
                            "    unc = (Test-Title '\\\\filesrv\\share\\proj')",
                            "    home_sub = (Test-Title 'C:\\Users\\AviTester\\work\\repo')",
                            "    long_trunc = (Test-Title $longPath)",
                            "    ctrl_strip = (Test-Title (\"C:\\work\\a\" + [char]7 + \"b\"))",
                            "}",
                            "ConvertTo-Json -InputObject $res -Compress",
                        ]
                    )
                    + "\n",
                    encoding="ascii",
                )
                cp = subprocess.run(
                    [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness), str(prompt_script)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=20.0,
                    check=False,
                )
                self.assertEqual(cp.returncode, 0, f"ps={ps_exe} rc={cp.returncode} stderr={cp.stderr!r} stdout={cp.stdout!r}")
                data = json.loads(cp.stdout.strip().splitlines()[-1])
                self.assertEqual(data["out_ok"], "ORIG|True|42")
                self.assertEqual(data["exit_ok"], 42)
                self.assertEqual(data["out_fail"], "ORIG|False|7")
                self.assertEqual(data["exit_fail"], 7)
                self.assertTrue(data["default_has_ps"])
                self.assertEqual(data["unc"], r"pwsh | \\unc")
                self.assertEqual(data["home_sub"], "pwsh | ~/work/repo")
                self.assertEqual(data["long_trunc"], "pwsh | .../leafdir")
                self.assertEqual(data["ctrl_strip"], "pwsh | C:/work/ab")

    def test_native_windows_session_hook_ps1_utf8_agy_exact_bytes_and_missing_exe(self) -> None:
        hook_script = REPO_ROOT / "integrations" / "powershell" / "session-hook.ps1"
        utf8_payload = json.dumps(
            {"session_id": "a1b2c3d4-1111-2222-3333-444444444444", "cwd": r"C:\项目\语音输入测试"},
            ensure_ascii=False,
        ).encode("utf-8") + b"\n"

        with tempfile.TemporaryDirectory(prefix="avi-win-hook-") as td:
            root = Path(td)
            empty_dir = root / "empty"
            empty_dir.mkdir()
            venv_dir = root / "venv"
            venv.EnvBuilder(with_pip=False, symlinks=False).create(str(venv_dir))
            stub_pkg = venv_dir / "Lib" / "site-packages" / "agent_voice_input"
            stub_pkg.mkdir(parents=True, exist_ok=True)
            (stub_pkg / "__init__.py").write_text("", encoding="utf-8")
            (stub_pkg / "_entry.py").write_text(
                "\n".join(
                    [
                        "import json, os, pathlib, sys",
                        "dump = os.environ.get('AVI_HOOK_DUMP_FILE', '')",
                        "raw = sys.stdin.buffer.read()",
                        "if dump:",
                        "    pathlib.Path(dump).write_bytes(raw)",
                        "    pathlib.Path(dump + '.argv').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            venv_scripts = venv_dir / "Scripts"
            self.assertTrue((venv_scripts / "python.exe").is_file())

            override_keys = {"PATH", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP"}
            base_win_env = {
                k: v
                for k, v in os.environ.items()
                if not k.upper().startswith("AGENT_VOICE_INPUT_") and k.upper() not in override_keys
            }
            for ps_exe in self._available_powershell_exes():
                # Windows PowerShell 5.1 needs `-InputFormat None` (matching production integrate.py)
                # to avoid hanging on redirected stdin in headless Session 0 runners; pwsh 7+ rejects it.
                ps_base_cmd = [ps_exe, "-NoProfile", "-NonInteractive"]
                if Path(ps_exe).name.lower() == "powershell.exe":
                    ps_base_cmd.extend(["-InputFormat", "None"])
                ps_base_cmd.extend(["-ExecutionPolicy", "Bypass", "-File", str(hook_script)])

                # 1. Missing both agent-voice-input.exe and python.exe -> silent degrade + exact agy 0x7B 0x7D 0x0A
                missing_env = {
                    **base_win_env,
                    "PATH": str(empty_dir),
                    "LOCALAPPDATA": str(empty_dir),
                    "USERPROFILE": str(empty_dir),
                    "TEMP": str(root),
                    "TMP": str(root),
                }
                for mode, want_out in (("agy", b"{}\n"), ("claude", b"")):
                    with self.subTest(case="missing_exe", ps_exe=ps_exe, mode=mode):
                        cp = subprocess.run(
                            [*ps_base_cmd, "-Mode", mode],
                            input=utf8_payload,
                            capture_output=True,
                            env=missing_env,
                            timeout=20.0,
                            check=False,
                        )
                        self.assertEqual(cp.returncode, 0, f"stderr={cp.stderr!r}")
                        self.assertEqual(cp.stdout, want_out)

                # 2. Missing agent-voice-input.exe -> python.exe -I -X utf8 fallback preserves raw UTF-8 Chinese stdin
                for mode, want_out in (("claude", b""), ("agy", b"{}\n")):
                    with self.subTest(case="python_fallback_utf8", ps_exe=ps_exe, mode=mode):
                        dump_file = root / f"dump_{Path(ps_exe).stem}_{mode}.bin"
                        fb_env = dict(missing_env)
                        fb_env["PATH"] = str(venv_scripts)
                        fb_env["AVI_HOOK_DUMP_FILE"] = str(dump_file)
                        cp = subprocess.run(
                            [*ps_base_cmd, "-Mode", mode],
                            input=utf8_payload,
                            capture_output=True,
                            env=fb_env,
                            timeout=20.0,
                            check=False,
                        )
                        self.assertEqual(cp.returncode, 0, f"stderr={cp.stderr!r}")
                        self.assertEqual(cp.stdout, want_out)
                        self.assertTrue(dump_file.is_file(), f"fallback python stub did not run for {ps_exe}/{mode}")
                        self.assertEqual(dump_file.read_bytes(), utf8_payload)
                        got_argv = json.loads(Path(str(dump_file) + ".argv").read_text(encoding="utf-8"))
                        self.assertEqual(got_argv, ["session-hook", "--cli", mode, "--quiet"])

    def test_native_windows_m2b_win32_ctypes_primitives_and_cim(self) -> None:
        my_pid = os.getpid()
        my_ppid = os.getppid()

        # 1. Real CreateToolhelp32Snapshot + PROCESSENTRY32W + ancestor chain
        parents = _os_compat._snapshot_windows_process_parents()
        self.assertIn(my_pid, parents)
        snap_ppid, snap_exe = parents[my_pid]
        self.assertEqual(snap_ppid, my_ppid)
        self.assertIn("python", snap_exe.lower())

        chain = _os_compat.iter_windows_ancestor_chain(my_pid)
        self.assertTrue(chain)
        self.assertEqual(chain[0][0], my_pid)
        if my_ppid > 0:
            self.assertIn(my_ppid, [pid for pid, _ in chain])

        # 2. Real GetProcessTimes creation time (stable positive integer)
        ct1 = _os_compat.get_windows_process_creation_time(my_pid)
        ct2 = _os_compat.get_windows_process_creation_time(my_pid)
        self.assertGreater(ct1, 0)
        self.assertEqual(ct1, ct2)

        # 3. Real Win32 LockFileEx cross-process probe + real PS 5.1 CIM single & batch cmdline queries
        with tempfile.TemporaryDirectory(prefix="avi-win-ctypes-") as td:
            root = Path(td)
            lock_path = root / "probe.lock"
            lock_path.write_bytes(b"0\n")
            ready_flag = root / "ready.flag"
            stop_flag = root / "stop.flag"
            self.assertEqual(_os_compat._probe_windows_file_lock_held(lock_path), "unlocked")

            child_code = (
                "import pathlib, sys, time\n"
                f"sys.path.insert(0, {str(SRC_ROOT)!r})\n"
                "from agent_voice_input._vendor.py_zerokit import file_lock\n"
                f"fl = file_lock.acquire({str(lock_path)!r}, blocking=False)\n"
                "try:\n"
                f"    pathlib.Path({str(ready_flag)!r}).write_text('1', encoding='ascii')\n"
                "    dl = time.monotonic() + 60.0\n"
                f"    stop = pathlib.Path({str(stop_flag)!r})\n"
                "    while not stop.exists() and time.monotonic() < dl:\n"
                "        time.sleep(0.02)\n"
                "finally:\n"
                "    fl.release()\n"
            )
            child = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            try:
                dl = time.monotonic() + 10.0
                while time.monotonic() < dl and not ready_flag.exists():
                    if child.poll() is not None:
                        err = child.stderr.read().decode("utf-8", errors="replace") if child.stderr else ""
                        self.fail(f"lock-holder child exited early rc={child.returncode}: {err}")
                    time.sleep(0.02)
                self.assertTrue(ready_flag.exists(), "lock-holder child did not acquire lock in time")
                self.assertEqual(_os_compat._probe_windows_file_lock_held(lock_path), "held")

                single_cmd = _os_compat.read_windows_process_cmdline(my_pid, timeout_sec=30.0)
                self.assertTrue(single_cmd, "single CIM query returned empty cmdline")
                self.assertIn("python", single_cmd[0].lower())

                batch_cmds = _os_compat.read_windows_process_cmdlines([my_pid, child.pid], timeout_sec=30.0)
                self.assertIn(my_pid, batch_cmds)
                self.assertIn(child.pid, batch_cmds)
                self.assertIn("python", batch_cmds[child.pid][0].lower())
            finally:
                stop_flag.write_text("1", encoding="ascii")
                try:
                    child.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3.0)
                if child.stderr is not None:
                    child.stderr.close()

            self.assertEqual(_os_compat._probe_windows_file_lock_held(lock_path), "unlocked")

        # 4. Real SHGetKnownFolderPath Documents lookup in a clean subprocess (immune to prior in-process
        #    os.environ patching) & CONOUT$ ctypes binding in a CREATE_NO_WINDOW detached child (zero host title pollution)
        docs_cp = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import json, sys\n"
                    f"sys.path.insert(0, {str(SRC_ROOT)!r})\n"
                    "from agent_voice_input import _os_compat\n"
                    "print(json.dumps(_os_compat._query_windows_known_documents_dir()))\n"
                ),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15.0,
            check=False,
        )
        self.assertEqual(docs_cp.returncode, 0, f"stderr={docs_cp.stderr!r}")
        docs_dir = json.loads(docs_cp.stdout.strip())
        self.assertTrue(docs_dir and os.path.isdir(docs_dir), f"expected existing Documents dir, got {docs_dir!r}")

        osc_cp = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import json, sys\n"
                    f"sys.path.insert(0, {str(SRC_ROOT)!r})\n"
                    "from agent_voice_input import _os_compat\n"
                    "print(json.dumps(_os_compat.write_windows_console_osc2('avi-detached-check')))\n"
                ),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            timeout=15.0,
            check=False,
        )
        self.assertEqual(osc_cp.returncode, 0, f"stderr={osc_cp.stderr!r}")
        self.assertIs(json.loads(osc_cp.stdout.strip()), False)

    def test_native_windows_python_powershell_title_parsing_differential(self) -> None:
        ps_exe = self._available_powershell_exes()[0]
        ps1_text = (REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1").read_text(encoding="ascii")
        start_idx = ps1_text.index("function Get-NormalizedWindowsShellTitle([string]$title) {")
        end_idx = ps1_text.index("\ntry {", start_idx)
        fn_src = ps1_text[start_idx:end_idx]

        titles = [
            "",
            "   ",
            "pwsh | C:/repoA",
            r"[1/2] pwsh | C:\repoA",
            r"[2/2] pwsh | C:\repoA",
            r"[1/2] Administrator: PS C:\repoA",
            r"[1/2] " + "\u280b" + r" pwsh | C:\repoA",
            r"0:0.0 PS C:\repoA",
            r"0:0.1 PS C:\repoA",
            "管理员: cmd | D:\\work\\proj",
            "pwsh | C:/work/[#12345678]",
            r"C:\Users\dev",
            "foo * bar",
            "* foo * bar",
            "agy \u00b7 ~/repo [#a1b2c3d4]",
            "claude [\u00a7AbCdEf] [@devbox]",
            "codex [#1a2b3c][@devbox]",
            "claude [claude:#DEADBEEF]",
            "old [#11112222] new [#33334444]",
            "codex 12345678-1111-2222-3333-444444444444",
            "0196abcd-1111-4222-8333-444444444444 - codex",
            "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444",
            "[2/2] root@box:/mnt/12345678-1111-4222-8333-444444444444",
            r"C:\mnt\12345678-1111-4222-8333-444444444444",
            r"dev@win:C:\mnt\12345678-1111-4222-8333-444444444444",
            "~/12345678-1111-4222-8333-444444444444/sub",
            "dev@box:/mnt/12345678-1111-4222-8333-444444444444 [codex:#a1b2c3d4]",
            "PS ~/work/12345678-1111-4222-8333-444444444444",
            "feat/codex-config",
            "[2/3] \u25cf claude \u00b7 repo [#cafe1234]",
            "PS ~/work",
            r"PS \\server\share",
            "\u280b agent-voice-input",
            "\u2819 agent-voice-input",
            "\u25d0   build   task  ",
            "\u2733 Claude Code",
            "\u00b7 Claude Code",
            "[1/2] \u280b zsh",
            "[1/2] \u2819 zsh",
            "[1/2] zsh",
            "[2/2] zsh",
            "Administrator: [1/2] \u280b zsh",
            "[1/2] Administrator: \u280b repo",
            '0:0.0 "bash"',
            '0:0.1 "bash"',
            '0:0.0 \u280b "bash"',
            "[1/2] 0:0.1 \u280b zsh",
            "[1/2] \u280b",
            "1:2* \u7ba1\u7406\u5458: \u25cf repo",
            "Administrator: \u280b repo",
            "\u7ba1\u7406\u5458: \u25cf repo",
            "  \u280b \u25d1 \u2734  ",
            "Administrator: \u280b",
            "Administrator: ",
            "[ . ] Action Required | proj | title | 01a2a3",
            "[ ! ] Action Required | proj | title | 01a2a3",
            "[ .. ] Action Required | proj | title | 01a2a3",
            "[ * ] Action Required | proj | title | 01a2a3",
            "[ \u00b7 ] Action Required | proj | title | 01a2a3",
            "[ \u2022 ] Action Required | proj | title | 01a2a3",
            "[1/2] [ ! ] \u280b bash",
            "[0:1] [ . ] proj",
            "[0:1] [ ! ] proj",
            "[0:1.2] [ .. ] proj",
            "[!] prod",
            "[!!] prod",
            "[!*] prod",
            "[0:1] tmux",
            "[main] repo",
            "[ ] repo",
            "[ . ]",
            "[ . ] \u280b",
            "[ ! ] *",
            "[ . ] \u280b repo",
            "[ . ] [1/2]",
            "[1/2] [ . ] \u280b",
            "[  !  ] prod",
            "proj\u00a0",
            "\u3000proj\u3000",
            "[\uff11/\uff12] [ . ] proj",
            "foo\u001fbar",
            "[ . ]\u00a0proj",
            "\u00a0",
            "foo\r\n  bar",
            "Ubuntu",
            "Windows PowerShell",
        ]
        with tempfile.TemporaryDirectory(prefix="avi-win-titlediff-") as td:
            harness = Path(td) / "title_diff.ps1"
            harness.write_text(
                "[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
                + fn_src
                + "\n$raw = [Console]::In.ReadToEnd()\n"
                + "$items = ConvertFrom-Json $raw\n"
                + "$out = @()\n"
                + "foreach ($it in $items) {\n"
                + "    $s = [string]$it\n"
                + "    $out += [ordered]@{ shell = (Get-NormalizedWindowsShellTitle $s); tok = (Get-TitleSessionToken $s); norm_title = (Get-NormalizedTerminalTitle $s) }\n"
                + "}\n"
                + "ConvertTo-Json -InputObject $out -Compress\n",
                encoding="ascii",
            )
            cp = subprocess.run(
                [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
                input=json.dumps(titles, ensure_ascii=True),
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=20.0,
                check=False,
            )
            self.assertEqual(cp.returncode, 0, f"stderr={cp.stderr!r}")
            ps_rows = json.loads(cp.stdout.strip())
            self.assertEqual(len(ps_rows), len(titles))
            from agent_voice_input.platform_common import normalize_terminal_title_for_drift

            for title, row in zip(titles, ps_rows):
                py_shell = normalize_explicit_windows_shell_title(title)
                hint = parse_window_title_hint(title)
                py_tok = hint.session_token if hint is not None else ""
                py_norm = normalize_terminal_title_for_drift(title)
                self.assertEqual(
                    row["shell"],
                    py_shell,
                    f"Get-NormalizedWindowsShellTitle diverged for {title!r}: ps={row['shell']!r} py={py_shell!r}",
                )
                self.assertEqual(
                    row["tok"],
                    py_tok,
                    f"Get-TitleSessionToken diverged for {title!r}: ps={row['tok']!r} py={py_tok!r}",
                )
                self.assertEqual(
                    row["norm_title"],
                    py_norm,
                    f"Get-NormalizedTerminalTitle diverged for {title!r}: ps={row['norm_title']!r} py={py_norm!r}",
                )
            by_title = dict(zip(titles, ps_rows))
            self.assertEqual(by_title[r"[1/2] pwsh | C:\repoA"]["shell"], "[1/2] pwsh | c:/repoa")
            self.assertEqual(by_title[r"[2/2] pwsh | C:\repoA"]["shell"], "[2/2] pwsh | c:/repoa")
            self.assertNotEqual(by_title[r"[1/2] pwsh | C:\repoA"]["shell"], by_title[r"[2/2] pwsh | C:\repoA"]["shell"])
            self.assertEqual(by_title[r"0:0.0 PS C:\repoA"]["shell"], "0:0.0 ps c:/repoa")
            self.assertEqual(by_title[r"0:0.1 PS C:\repoA"]["shell"], "0:0.1 ps c:/repoa")
            self.assertNotEqual(by_title[r"0:0.0 PS C:\repoA"]["shell"], by_title[r"0:0.1 PS C:\repoA"]["shell"])
            self.assertEqual(by_title["foo * bar"]["norm_title"], "foo * bar")

    def test_native_windows_win_shim_real_paste_recheck_and_rollback(self) -> None:
        """Execute the real win_shim.ps1 paste branch in PS 5.1 with injectable foreground & clipboard double."""
        ps_exe = self._available_powershell_exes()[0]
        ps1_text = (REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1").read_text(encoding="ascii")

        # Extract unmodified helper functions and exact paste branch from win_shim.ps1
        helper_start = ps1_text.index("function Invoke-Tone([string]$kind)")
        helper_end = ps1_text.index("\ntry {\n    [VoiceWinShim]::EnableDpiAwareness()", helper_start)
        helper_src = ps1_text[helper_start:helper_end]

        paste_hdr = '} elseif ($op -eq "paste") {'
        paste_start = ps1_text.index(paste_hdr) + len(paste_hdr)
        paste_end = ps1_text.index('} elseif ($op -eq "rec_start") {', paste_start)
        paste_body_src = ps1_text[paste_start:paste_end]

        stub_cs = r"""
using System;
using System.Collections.Generic;

public static class VoiceWinShim {
    private sealed class FgSample {
        public long Hwnd;
        public string Proc;
        public string Title;
    }

    private static readonly Queue<FgSample> _fgQueue = new Queue<FgSample>();
    public static string ClipText = "";
    public static uint ClipSeq = 10u;
    public static bool OwnedBySelf = false;
    public static uint ExpectedSeq = 0u;
    public static ulong NextToken = 0UL;
    public static ulong ExpectedToken = 0UL;
    public static string SavedClip = null;
    public static bool RestorePending = false;
    public static bool KeysDown = false;
    public static string UserCopyAfterTransient = null;
    public static bool FailNextPersistentSet = false;
    public static int FailNextOpenCount = 0;
    public static bool FailSendInput = false;
    public static uint PartialSendInputSent = 0u;
    public static long SimulatedPasteShortcutSeq = 0L;
    public static uint[] SimulatedConsumedIds = new uint[0];
    public static int TransientWriteCalls = 0;
    public static int PersistentWriteCalls = 0;
    public static int FlushCalls = 0;
    public static int CancelCalls = 0;
    public static int ArmCalls = 0;
    public static int PromoteCalls = 0;
    public static int SendPasteCalls = 0;
    public static readonly List<string> ToneCalls = new List<string>();

    public static void Reset(string initialClip) {
        _fgQueue.Clear();
        ClipText = initialClip ?? "";
        ClipSeq = 10u;
        OwnedBySelf = false;
        ExpectedSeq = 0u;
        ExpectedToken = 0UL;
        SavedClip = null;
        RestorePending = false;
        KeysDown = false;
        UserCopyAfterTransient = null;
        FailNextPersistentSet = false;
        FailNextOpenCount = 0;
        FailSendInput = false;
        PartialSendInputSent = 0u;
        SimulatedPasteShortcutSeq = 0L;
        SimulatedConsumedIds = new uint[0];
        TransientWriteCalls = 0;
        PersistentWriteCalls = 0;
        FlushCalls = 0;
        CancelCalls = 0;
        ArmCalls = 0;
        PromoteCalls = 0;
        SendPasteCalls = 0;
        ToneCalls.Clear();
    }

    public static void EnqueueFg(long hwnd, string proc, string title) {
        _fgQueue.Enqueue(new FgSample { Hwnd = hwnd, Proc = proc ?? "", Title = title ?? "" });
    }

    public static void PlayTone(string kind, bool enabled) {
        if (enabled) ToneCalls.Add(kind ?? "");
    }

    public static bool IsDeadlineExceeded(long startTick, int deadlineMs) {
        return false;
    }

    public static void QueryForeground(out long hwnd, out int pid, out string procName, out string title) {
        pid = 0;
        if (_fgQueue.Count == 0) {
            hwnd = 0L; procName = ""; title = "";
            return;
        }
        FgSample s = _fgQueue.Dequeue();
        hwnd = s.Hwnd; procName = s.Proc; title = s.Title;
    }

    public static void QueryForeground(out long hwnd, out string procName, out string title) {
        int ignoredPid;
        QueryForeground(out hwnd, out ignoredPid, out procName, out title);
    }

    public static long PhysicalKeyDownCount { get { return 0L; } }
    public static long PasteShortcutSeq { get { return SimulatedPasteShortcutSeq; } }
    public static bool IsAnyMouseButtonDown() { return false; }
    public static uint[] GetConsumedFallbackIdsSnapshot() { return SimulatedConsumedIds; }
    public static bool PromotePendingRestoreToClearOnly(uint targetFallbackId) { PromoteCalls++; return targetFallbackId > 0u; }

    public static bool IsAnyPasteBlockingKeyDown() {
        return KeysDown;
    }

    public static bool IsCurrentTransientClipOwned() {
        return (ExpectedToken != 0UL) && (ExpectedSeq != 0u) && OwnedBySelf && (ClipSeq == ExpectedSeq);
    }

    public static void CancelPendingClipRestore() {
        CancelCalls++;
        RestorePending = false;
        ExpectedSeq = 0u;
        ExpectedToken = 0UL;
        SavedClip = null;
    }

    public static void ArmPendingClipRestore() {
        if (RestorePending) ArmCalls++;
    }

    public static void FlushPendingClipRestore() {
        FlushCalls++;
        if (!RestorePending) return;
        string snap = SavedClip;
        uint expSeq = ExpectedSeq;
        CancelPendingClipRestore();
        if (snap != null && ClipSeq == expSeq && OwnedBySelf) {
            ClipText = snap;
            ClipSeq++;
        }
    }

    public static bool WriteClipTextOnce(string text, bool transientForPaste, long startTick, int deadlineMs) {
        string ignored;
        return WriteClipTextOnce(text, transientForPaste, startTick, deadlineMs, false, out ignored);
    }

    public static bool WriteClipTextOnce(
        string text,
        bool transientForPaste,
        long startTick,
        int deadlineMs,
        bool requireOwnedTransient,
        out string failReason
    ) {
        uint ignoredSeq;
        return WriteClipTextOnce(text, transientForPaste, startTick, deadlineMs, requireOwnedTransient, 0u, false, out ignoredSeq, out failReason);
    }

    public static bool WriteClipTextOnce(
        string text,
        bool transientForPaste,
        long startTick,
        int deadlineMs,
        bool requireOwnedTransient,
        uint clearAfterPasteIfFallbackId,
        bool requireRestorableSnapshot,
        out uint verifiedPersistentSeq,
        out string failReason
    ) {
        verifiedPersistentSeq = 0u;
        failReason = "";
        if (!transientForPaste) {
            PersistentWriteCalls++;
            if (requireOwnedTransient && !IsCurrentTransientClipOwned()) {
                CancelPendingClipRestore();
                failReason = "clipboard_changed";
                return false;
            }
            if (FailNextPersistentSet) {
                FailNextPersistentSet = false;
                failReason = "clipboard_set_failed";
                return false;
            }
            ClipText = text ?? "";
            ClipSeq++;
            OwnedBySelf = true;
            CancelPendingClipRestore();
            verifiedPersistentSeq = ClipSeq;
            return true;
        }
        if (FailNextOpenCount > 0) {
            FailNextOpenCount--;
            failReason = "clipboard_open_failed";
            return false;
        }
        TransientWriteCalls++;
        string prevSnap = ClipText;
        ClipText = text ?? "";
        ClipSeq++;
        OwnedBySelf = true;
        NextToken++;
        ExpectedToken = NextToken;
        ExpectedSeq = ClipSeq;
        SavedClip = prevSnap;
        RestorePending = true;
        if (UserCopyAfterTransient != null) {
            string fresh = UserCopyAfterTransient;
            UserCopyAfterTransient = null;
            ClipText = fresh;
            ClipSeq++;
            OwnedBySelf = false;
        }
        return true;
    }

    public static bool SendPasteChord(string chord, out uint sentCount, out uint expectedCount, out int win32Error) {
        SendPasteCalls++;
        if (PartialSendInputSent > 0u) {
            sentCount = PartialSendInputSent;
            expectedCount = 4u;
            win32Error = 5;
            return false;
        }
        if (FailSendInput) {
            sentCount = 0u;
            expectedCount = 4u;
            win32Error = 5;
            return false;
        }
        sentCount = 4u;
        expectedCount = 4u;
        win32Error = 0;
        return true;
    }

    public static string ClassifySendInputResult(uint sent, uint expected) {
        if (sent == 0u) return "send_input_failed";
        if (sent < expected) return "send_input_partial";
        return "ok";
    }
}
"""
        harness_ps1 = "\n".join(
            [
                "$ErrorActionPreference = 'Stop'",
                "[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
                "Add-Type -TypeDefinition @'",
                stub_cs,
                "'@",
                "$Beep = 1",
                '$AllowedTerminals = @("windowsterminal", "openconsole", "mintty", "wezterm", "wezterm-gui", "alacritty", "ghostty", "conhost", "putty", "tabby", "hyper", "kitty", "rio", "warp")',
                "$script:Replies = New-Object 'System.Collections.Generic.List[object]'",
                "function Write-JsonLine($obj) { $script:Replies.Add($obj) }",
                helper_src,
                "function Invoke-RealPasteBranch($cmdObj) {",
                "    $script:Replies.Clear()",
                "    $seq = if ($null -ne $cmdObj.seq_id) { [int]$cmdObj.seq_id } else { 0 }",
                "    $cmdEnqueuedTick = [System.Diagnostics.Stopwatch]::GetTimestamp()",
                paste_body_src,
                "    return [ordered]@{",
                "        reply = $(if ($script:Replies.Count -gt 0) { $script:Replies[$script:Replies.Count - 1] } else { $null })",
                "        reply_count = $script:Replies.Count",
                "        clip_text = [VoiceWinShim]::ClipText",
                "        clip_seq = [uint32][VoiceWinShim]::ClipSeq",
                "        restore_pending = [bool][VoiceWinShim]::RestorePending",
                "        transient_writes = [int][VoiceWinShim]::TransientWriteCalls",
                "        persistent_writes = [int][VoiceWinShim]::PersistentWriteCalls",
                "        flush_calls = [int][VoiceWinShim]::FlushCalls",
                "        cancel_calls = [int][VoiceWinShim]::CancelCalls",
                "        arm_calls = [int][VoiceWinShim]::ArmCalls",
                "        promote_calls = [int][VoiceWinShim]::PromoteCalls",
                "        send_paste_calls = [int][VoiceWinShim]::SendPasteCalls",
                "        tones = @([VoiceWinShim]::ToneCalls.ToArray())",
                "    }",
                "}",
                "$raw = [Console]::In.ReadToEnd()",
                "$scenarios = ConvertFrom-Json $raw",
                "$results = @()",
                "foreach ($sc in $scenarios) {",
                "    [VoiceWinShim]::Reset([string]$sc.initial_clip)",
                "    foreach ($fg in $sc.fg_samples) {",
                "        [VoiceWinShim]::EnqueueFg([long]$fg.hwnd, [string]$fg.proc, [string]$fg.title)",
                "    }",
                "    if ($null -ne $sc.user_copy_after_transient) {",
                "        [VoiceWinShim]::UserCopyAfterTransient = [string]$sc.user_copy_after_transient",
                "    }",
                "    if ($null -ne $sc.fail_next_persistent_set) {",
                "        [VoiceWinShim]::FailNextPersistentSet = [bool]$sc.fail_next_persistent_set",
                "    }",
                "    if ($null -ne $sc.fail_next_open_count) {",
                "        [VoiceWinShim]::FailNextOpenCount = [int]$sc.fail_next_open_count",
                "    }",
                "    if ($null -ne $sc.fail_send_input) {",
                "        [VoiceWinShim]::FailSendInput = [bool]$sc.fail_send_input",
                "    }",
                "    if ($null -ne $sc.partial_send_input_sent) {",
                "        [VoiceWinShim]::PartialSendInputSent = [uint32]$sc.partial_send_input_sent",
                "    }",
                "    if ($null -ne $sc.paste_shortcut_seq) {",
                "        [VoiceWinShim]::SimulatedPasteShortcutSeq = [long]$sc.paste_shortcut_seq",
                "    }",
                "    if ($null -ne $sc.consumed_ids) {",
                "        $cList = New-Object 'System.Collections.Generic.List[uint32]'",
                "        foreach ($cid in @($sc.consumed_ids)) { $cList.Add([uint32]$cid) }",
                "        [VoiceWinShim]::SimulatedConsumedIds = $cList.ToArray()",
                "    }",
                "    $r = Invoke-RealPasteBranch $sc.cmd",
                "    $r.name = [string]$sc.name",
                "    $results += $r",
                "}",
                "ConvertTo-Json -InputObject $results -Depth 6 -Compress",
            ]
        )

        scenarios = [
            {
                "name": "same_tab_spinner_allowed",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "[1/2] \u2819 zsh"},
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "Administrator: [1/2] zsh"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 1,
                    "text": "dictated speech",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_title": "[1/2] zsh",
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "winMatch1_tab_index_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "[2/2] zsh"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 2,
                    "text": "dictated speech",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_title": "[1/2] zsh",
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "winMatch1_tmux_pane_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": '0:0.1 "bash"'},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 3,
                    "text": "dictated speech",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_title": '0:0.0 "bash"',
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "winMatch2_tab_switch_owned_transient_persists",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "[1/2] \u2819 zsh"},
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "[2/2] zsh"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 4,
                    "text": "race speech",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_title": "[1/2] zsh",
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "winMatch2_tmux_switch_user_recopied_no_overwrite",
                "initial_clip": "prior_clip",
                "user_copy_after_transient": "user_fresh_copy",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": '0:0.0 "bash"'},
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": '0:0.1 "bash"'},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 5,
                    "text": "race speech",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_title": '0:0.0 "bash"',
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "winMatch2_tab_switch_persistent_fail_flushes_restore",
                "initial_clip": "prior_clip",
                "fail_next_persistent_set": True,
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "[1/2] zsh"},
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "[2/2] zsh"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 6,
                    "text": "race speech",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_title": "[1/2] zsh",
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "desktop_title_exact_match_allowed",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 600, "proc": "Claude.exe", "title": "  Weekly Plan - Claude  "},
                    {"hwnd": 600, "proc": "Claude.exe", "title": "Weekly Plan - Claude"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 7,
                    "text": "desktop speech",
                    "target_hwnd": 600,
                    "expect_terminal": False,
                    "expect_process": "claude",
                    "expect_desktop_title": "Weekly Plan - Claude",
                    "paste_chord": "ctrl_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "desktop_title_winMatch1_spinner_exact_mismatch_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 600, "proc": "Claude.exe", "title": "\u280b Weekly Plan - Claude"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 8,
                    "text": "desktop speech",
                    "target_hwnd": 600,
                    "expect_terminal": False,
                    "expect_process": "claude",
                    "expect_desktop_title": "Weekly Plan - Claude",
                    "paste_chord": "ctrl_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "desktop_title_winMatch2_chat_switch_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 600, "proc": "Claude.exe", "title": "Weekly Plan - Claude"},
                    {"hwnd": 600, "proc": "Claude.exe", "title": "Other Chat - Claude"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 9,
                    "text": "desktop race speech",
                    "target_hwnd": 600,
                    "expect_terminal": False,
                    "expect_process": "claude",
                    "expect_desktop_title": "Weekly Plan - Claude",
                    "paste_chord": "ctrl_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "m5_same_token_cross_cli_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "agy [#a1b2c3d4]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 10,
                    "text": "codex only",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "m5_ambiguous_host_vs_local_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 11,
                    "text": "ambig only",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_host_tag": "__ambiguous__",
                    "no_fallback_write": True,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "r2_empty_host_tag_vs_local_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4] [@]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 110,
                    "text": "local only",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "r2_unclosed_host_tag_vs_local_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4] [@devbox"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 111,
                    "text": "local only",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "r2_trailing_unclosed_host_tag_vs_remote_blocked",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4] [@devbox] [@trunc"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 112,
                    "text": "devbox only",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "devbox",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "r2_duplicate_same_host_tag_allowed",
                "initial_clip": "prior_clip",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4] [@DevBox.] [@devbox]"},
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4] [@DevBox.] [@devbox]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 113,
                    "text": "dup devbox ok",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "devbox",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "m8_clipboard_open_failed_preserved",
                "initial_clip": "prior_clip",
                "fail_next_open_count": 3,
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 12,
                    "text": "retry open fail",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "m7_paste_shortcut_activity_returns_consumed_ids",
                "initial_clip": "prior_clip",
                "paste_shortcut_seq": 6,
                "consumed_ids": [102],
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 13,
                    "text": "slot a",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "expected_paste_shortcut_seq": 5,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "m2_send_input_fail_does_not_promote",
                "initial_clip": "slot_a_fallback",
                "fail_send_input": True,
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 14,
                    "text": "slot_a_fallback",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "clear_after_paste_if_fallback_id": 101,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "m2_send_input_ok_promotes_after_inject",
                "initial_clip": "slot_a_fallback",
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 15,
                    "text": "slot_a_fallback",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "clear_after_paste_if_fallback_id": 101,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
            {
                "name": "b4_send_input_partial_arms_restore_without_promote",
                "initial_clip": "slot_a_fallback",
                "partial_send_input_sent": 2,
                "fg_samples": [
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                    {"hwnd": 500, "proc": "WindowsTerminal.exe", "title": "codex [#a1b2c3d4]"},
                ],
                "cmd": {
                    "cmd": "paste",
                    "seq_id": 16,
                    "text": "slot_a_fallback",
                    "target_hwnd": 500,
                    "expect_terminal": False,
                    "expect_process": "windowsterminal",
                    "expect_session_token": "a1b2c3d4",
                    "expect_host_tag": "",
                    "expect_cli": "codex",
                    "no_fallback_write": True,
                    "clear_after_paste_if_fallback_id": 101,
                    "paste_chord": "ctrl_shift_v",
                    "deadline_ms": 3800,
                },
            },
        ]

        with tempfile.TemporaryDirectory(prefix="avi-win-real-paste-") as td:
            harness_path = Path(td) / "real_paste_harness.ps1"
            harness_path.write_text(harness_ps1 + "\n", encoding="ascii")
            cp = subprocess.run(
                [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness_path)],
                input=json.dumps(scenarios, ensure_ascii=True),
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=30.0,
                check=False,
            )
            self.assertEqual(cp.returncode, 0, f"stderr={cp.stderr!r}\nstdout={cp.stdout!r}")
            rows = {r["name"]: r for r in json.loads(cp.stdout.strip())}

        # 1. Same tab spinner animation -> pasted=true, SendPasteChord + ArmPendingClipRestore invoked
        r1 = rows["same_tab_spinner_allowed"]
        self.assertEqual(r1["reply_count"], 1)
        self.assertTrue(r1["reply"]["pasted"])
        self.assertTrue(r1["reply"]["clipboard"])
        self.assertEqual(r1["reply"]["reason"], "ok")
        self.assertEqual(r1["send_paste_calls"], 1)
        self.assertEqual(r1["arm_calls"], 1)
        self.assertEqual(r1["transient_writes"], 1)
        self.assertEqual(r1["persistent_writes"], 0)

        # 2 & 3. First-check ($winMatch) blocks [1/2]->[2/2] and 0:0.0->0:0.1 before any transient write
        for name in ("winMatch1_tab_index_blocked", "winMatch1_tmux_pane_blocked"):
            r = rows[name]
            self.assertEqual(r["reply_count"], 1, msg=name)
            self.assertFalse(r["reply"]["pasted"], msg=name)
            self.assertTrue(r["reply"]["clipboard"], msg=name)
            self.assertEqual(r["reply"]["reason"], "focus_changed", msg=name)
            self.assertEqual(r["transient_writes"], 0, msg=name)
            self.assertEqual(r["persistent_writes"], 1, msg=name)
            self.assertEqual(r["send_paste_calls"], 0, msg=name)
            self.assertEqual(r["clip_text"], "dictated speech", msg=name)
            self.assertEqual(r["tones"], ["focus"], msg=name)

        # 4. Second-check ($winMatch2) tab switch with owned transient -> persistent downgrade + focus_changed
        r4 = rows["winMatch2_tab_switch_owned_transient_persists"]
        self.assertEqual(r4["reply_count"], 1)
        self.assertFalse(r4["reply"]["pasted"])
        self.assertTrue(r4["reply"]["clipboard"])
        self.assertEqual(r4["reply"]["reason"], "focus_changed")
        self.assertEqual(r4["transient_writes"], 1)
        self.assertEqual(r4["persistent_writes"], 1)
        self.assertEqual(r4["send_paste_calls"], 0)
        self.assertEqual(r4["flush_calls"], 0)
        self.assertFalse(r4["restore_pending"])
        self.assertEqual(r4["clip_text"], "race speech")
        self.assertEqual(r4["tones"], ["focus"])

        # 5. Second-check ($winMatch2) tmux switch + user copied fresh text -> clipboard_changed, NEVER overwrite
        r5 = rows["winMatch2_tmux_switch_user_recopied_no_overwrite"]
        self.assertEqual(r5["reply_count"], 1)
        self.assertFalse(r5["reply"]["pasted"])
        self.assertFalse(r5["reply"]["clipboard"])
        self.assertEqual(r5["reply"]["reason"], "clipboard_changed")
        self.assertEqual(r5["transient_writes"], 1)
        self.assertEqual(r5["persistent_writes"], 1)
        self.assertEqual(r5["send_paste_calls"], 0)
        self.assertEqual(r5["flush_calls"], 0)
        self.assertFalse(r5["restore_pending"])
        self.assertEqual(r5["clip_text"], "user_fresh_copy")
        self.assertEqual(r5["tones"], [])

        # 6. Second-check ($winMatch2) persistent downgrade failure -> FlushPendingClipRestore restores prior_clip
        r6 = rows["winMatch2_tab_switch_persistent_fail_flushes_restore"]
        self.assertEqual(r6["reply_count"], 1)
        self.assertFalse(r6["reply"]["pasted"])
        self.assertFalse(r6["reply"]["clipboard"])
        self.assertEqual(r6["reply"]["reason"], "clipboard_failed")
        self.assertEqual(r6["transient_writes"], 1)
        self.assertEqual(r6["persistent_writes"], 1)
        self.assertEqual(r6["send_paste_calls"], 0)
        self.assertEqual(r6["flush_calls"], 1)
        self.assertFalse(r6["restore_pending"])
        self.assertEqual(r6["clip_text"], "prior_clip")
        self.assertEqual(r6["tones"], [])

        # 7. expect_desktop_title exact match (ignoring outer whitespace only) -> pasted=true
        r7 = rows["desktop_title_exact_match_allowed"]
        self.assertEqual(r7["reply_count"], 1)
        self.assertTrue(r7["reply"]["pasted"])
        self.assertTrue(r7["reply"]["clipboard"])
        self.assertEqual(r7["reply"]["reason"], "ok")
        self.assertEqual(r7["send_paste_calls"], 1)
        self.assertEqual(r7["arm_calls"], 1)
        self.assertEqual(r7["transient_writes"], 1)
        self.assertEqual(r7["persistent_writes"], 0)

        # 8. expect_desktop_title does NOT strip terminal spinners (exact compare) -> blocked at $winMatch
        r8 = rows["desktop_title_winMatch1_spinner_exact_mismatch_blocked"]
        self.assertEqual(r8["reply_count"], 1)
        self.assertFalse(r8["reply"]["pasted"])
        self.assertTrue(r8["reply"]["clipboard"])
        self.assertEqual(r8["reply"]["reason"], "focus_changed")
        self.assertEqual(r8["transient_writes"], 0)
        self.assertEqual(r8["persistent_writes"], 1)
        self.assertEqual(r8["send_paste_calls"], 0)
        self.assertEqual(r8["clip_text"], "desktop speech")
        self.assertEqual(r8["tones"], ["focus"])

        # 9. expect_desktop_title drift at $winMatch2 -> downgrades owned transient to persistent fallback
        r9 = rows["desktop_title_winMatch2_chat_switch_blocked"]
        self.assertEqual(r9["reply_count"], 1)
        self.assertFalse(r9["reply"]["pasted"])
        self.assertTrue(r9["reply"]["clipboard"])
        self.assertEqual(r9["reply"]["reason"], "focus_changed")
        self.assertEqual(r9["transient_writes"], 1)
        self.assertEqual(r9["persistent_writes"], 1)
        self.assertEqual(r9["send_paste_calls"], 0)
        self.assertFalse(r9["restore_pending"])
        self.assertEqual(r9["clip_text"], "desktop race speech")
        self.assertEqual(r9["tones"], ["focus"])

        # 10. M5 / R2: same token cross-CLI, ambiguous, empty, or unclosed host tags blocked; duplicate same host allowed
        for name in (
            "m5_same_token_cross_cli_blocked",
            "m5_ambiguous_host_vs_local_blocked",
            "r2_empty_host_tag_vs_local_blocked",
            "r2_unclosed_host_tag_vs_local_blocked",
            "r2_trailing_unclosed_host_tag_vs_remote_blocked",
        ):
            r = rows[name]
            self.assertFalse(r["reply"]["pasted"], msg=name)
            self.assertEqual(r["reply"]["reason"], "focus_changed", msg=name)
            self.assertEqual(r["send_paste_calls"], 0, msg=name)
        r_dup = rows["r2_duplicate_same_host_tag_allowed"]
        self.assertTrue(r_dup["reply"]["pasted"])
        self.assertEqual(r_dup["send_paste_calls"], 1)

        # 11. M8: 3 consecutive clipboard_open_failed preserved verbatim as clipboard_open_failed
        r11 = rows["m8_clipboard_open_failed_preserved"]
        self.assertFalse(r11["reply"]["pasted"])
        self.assertEqual(r11["reply"]["reason"], "clipboard_open_failed")
        self.assertEqual(r11["send_paste_calls"], 0)

        # 12. M7: no_fallback_write paste_shortcut_activity returns consumed_fallback_ids
        r12 = rows["m7_paste_shortcut_activity_returns_consumed_ids"]
        self.assertFalse(r12["reply"]["pasted"])
        self.assertEqual(r12["reply"]["reason"], "paste_shortcut_activity")
        self.assertEqual(r12["reply"]["consumed_fallback_ids"], [102])
        self.assertEqual(r12["send_paste_calls"], 0)

        # 13. M2: PromotePendingRestoreToClearOnly called ONLY when SendPasteChord succeeds, NOT when SendInput fails
        r13a = rows["m2_send_input_fail_does_not_promote"]
        self.assertFalse(r13a["reply"]["pasted"])
        self.assertEqual(r13a["reply"]["reason"], "send_input_failed")
        self.assertEqual(r13a["promote_calls"], 0)
        self.assertEqual(r13a["flush_calls"], 1)
        self.assertEqual(r13a["clip_text"], "slot_a_fallback")

        r13b = rows["m2_send_input_ok_promotes_after_inject"]
        self.assertTrue(r13b["reply"]["pasted"])
        self.assertEqual(r13b["promote_calls"], 1)
        self.assertEqual(r13b["arm_calls"], 1)

        # 14. B4: send_input_partial in no_fallback_write arms 1.2s restore without flush or promote
        r14 = rows["b4_send_input_partial_arms_restore_without_promote"]
        self.assertFalse(r14["reply"]["pasted"])
        self.assertEqual(r14["reply"]["reason"], "send_input_partial")
        self.assertEqual(r14["reply"]["send_input_sent"], 2)
        self.assertEqual(r14["reply"]["send_input_expected"], 4)
        self.assertEqual(r14["promote_calls"], 0)
        self.assertEqual(r14["flush_calls"], 0)
        self.assertEqual(r14["arm_calls"], 1)
        self.assertTrue(r14["restore_pending"])


if __name__ == "__main__":
    unittest.main()
