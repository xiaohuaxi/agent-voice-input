"""Offline unit tests for native Windows M2-A desktop routing, cross-platform paths/URIs, and SQLite WAL guards.

All tests execute natively on both POSIX and Windows with zero skipped test cases.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input import _remote_probe  # noqa: E402
from agent_voice_input import workspace_agy  # noqa: E402
from agent_voice_input import workspace_claude  # noqa: E402
from agent_voice_input import workspace_codex  # noqa: E402
from agent_voice_input import workspace_ctx  # noqa: E402
from agent_voice_input.app_scope import (  # noqa: E402
    IdeTitleInfo,
    classify_window_category,
    is_antigravity_ide_window,
    is_claude_desktop_window,
    is_codex_desktop_window,
    is_terminal_window,
    is_windows_terminal_process,
    parse_ide_window_title,
)
from agent_voice_input.platform_common import ForegroundWindow  # noqa: E402


@contextlib.contextmanager
def _without_os_getuid():
    """Temporarily remove ``os.getuid`` on POSIX to simulate Windows stdlib ``os``."""
    had_getuid = hasattr(os, "getuid")
    orig = getattr(os, "getuid", None)
    if had_getuid:
        delattr(os, "getuid")
    try:
        yield
    finally:
        if had_getuid and orig is not None:
            setattr(os, "getuid", orig)


def _create_wal_sqlite(db_path: Path, init_sql: str, wal_sql: str = "") -> sqlite3.Connection:
    """Create a WAL-mode SQLite DB and optionally hold an open writer with uncheckpointed WAL data."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    mode_row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    assert mode_row is not None and str(mode_row[0]).lower() == "wal", f"WAL mode not active: {mode_row!r}"
    conn.executescript(init_sql)
    conn.commit()
    if wal_sql:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.executescript(wal_sql)
        conn.commit()
        wal_file = Path(f"{db_path}-wal")
        assert wal_file.exists() and wal_file.stat().st_size > 0, f"Expected live uncheckpointed WAL: {wal_file}"
    return conn


class TestWindowsPathsUriUncAndBroadDirs(unittest.TestCase):
    """Cross-platform pure-string path, URI, UNC, broad-root, and case-folding contracts."""

    def test_file_uri_drive_slash_and_case_folding(self) -> None:
        self.assertEqual(_remote_probe._normalize_cwd("file:///C:/repos/app"), "C:/repos/app")
        self.assertEqual(_remote_probe._normalize_cwd("file:///c%3A/Repos/App/"), "C:/Repos/App")
        self.assertEqual(_remote_probe._normalize_cwd("file://localhost/d:/Work/Proj/"), "D:/Work/Proj")
        self.assertEqual(_remote_probe._normalize_cwd(r"c:\Repos\My-App\\"), "C:/Repos/My-App")
        self.assertEqual(_remote_probe._normalize_cwd("file:///C:"), "C:/")
        self.assertEqual(_remote_probe._normalize_cwd(r"C:\\"), "C:/")

        # Workspace URI decoding strips leading / for Windows drive URIs, accepts bare Windows drive paths,
        # and blocks them on WSL
        self.assertEqual(
            workspace_ctx._decode_structured_workspace_uri("file:///c%3A/Repos/MyApp/", wsl=False),
            "C:/Repos/MyApp",
        )
        self.assertEqual(
            workspace_ctx._decode_structured_workspace_uri(r"C:\Repos\MyApp", wsl=False),
            "C:/Repos/MyApp",
        )
        self.assertEqual(
            workspace_ctx._decode_structured_workspace_uri("file:///C:/Repos/MyApp", wsl=True),
            "",
        )
        self.assertEqual(
            workspace_ctx._decode_structured_workspace_uri(r"C:\Repos\MyApp", wsl=True),
            "",
        )
        self.assertEqual(
            workspace_agy._normalize_unresolved_agy_uri(r"C:\Repos\MyApp"),
            "c:/repos/myapp",
        )
        self.assertEqual(
            _remote_probe._decode_agy_cli_workspace_uri("file:///c%3A/Repos/MyApp/", wsl=False),
            "C:/Repos/MyApp",
        )
        self.assertEqual(
            _remote_probe._decode_agy_cli_workspace_uri(r"c:\Repos\MyApp", wsl=False),
            "C:/Repos/MyApp",
        )
        self.assertEqual(
            _remote_probe._decode_agy_cli_workspace_uri(r"c:\Repos\MyApp", wsl=True),
            "",
        )

        # Case-insensitive & slash-agnostic NTFS matching without sibling prefix confusion
        win_home = Path("C:/Users/Alice")
        self.assertEqual(
            _remote_probe._cwd_match_rank(r"C:\Repos\My-App", "file:///c%3A/repos/my-app/", win_home, wsl=False),
            2,
        )
        self.assertEqual(
            _remote_probe._cwd_match_rank(r"c:\repos\my-app\src\api", "C:/Repos/My-App", win_home, wsl=False),
            1,
        )
        self.assertEqual(
            _remote_probe._cwd_match_rank(r"C:\Repos\My-App-2", r"C:\Repos\My-App", win_home, wsl=False),
            0,
        )
        self.assertTrue(
            _remote_probe._is_path_under_dir(r"c:\Users\Alice\.claude\projects\p\a.jsonl", Path("C:/users/alice/.claude/projects"), wsl=False)
        )
        self.assertFalse(
            _remote_probe._is_path_under_dir(r"c:\Users\Alice\.claude\projects-evil\a.jsonl", Path("C:/users/alice/.claude/projects"), wsl=False)
        )

        # Home tilde expansion supports both ~/ and ~\
        self.assertEqual(
            workspace_ctx._expand_home_prefix(r"~\repos\app", Path("/fake/home")),
            str(Path("/fake/home") / "repos" / "app"),
        )
        self.assertEqual(
            _remote_probe._expand_remote_path(r"~\repos\app", Path("/fake/home")),
            _remote_probe._normalize_cwd(str(Path("/fake/home") / "repos" / "app")),
        )

    def test_unc_and_device_paths_blocked_on_all_platforms(self) -> None:
        unc_samples = (
            r"\\server\share\repo",
            "//server/share/repo",
            r"/\server/share/repo",
            r"\/server\share\repo",
            r"\\?\UNC\server\share\repo",
            r"\\?\C:\repos\app",
            r"\\.\PhysicalDrive0",
            "file://server/share/repo",
            "file:////server/share/repo",
            "file://///server/share/repo",
            r"file:///\\server\share\repo",
            "file:///%5Cserver/share/repo",
            "file:///%5c%5cserver/share/repo",
            "file:///%2Fserver/share/repo",
            "file://localhost/%5Cserver/share/repo",
            "file://localhost/%2Fserver/share/repo",
        )
        win_home = Path("C:/Users/Alice")
        sessions_root = Path("C:/Users/Alice/.codex/sessions")
        with (
            mock.patch.object(os.path, "realpath", side_effect=AssertionError("unexpected os.path.realpath")),
            mock.patch.object(os, "stat", side_effect=AssertionError("unexpected os.stat")),
            mock.patch.object(os, "lstat", side_effect=AssertionError("unexpected os.lstat")),
        ):
            for sample in unc_samples:
                with self.subTest(unc=sample):
                    self.assertTrue(_remote_probe._is_unc_or_device_path_str(sample))
                    self.assertTrue(_remote_probe._is_wsl_slow_mount_str(sample))
                    if not sample.lower().startswith("file://server/"):
                        self.assertEqual(_remote_probe._normalize_cwd(sample, wsl=False), "")
                    self.assertEqual(_remote_probe._safe_realpath(sample, wsl=False), "")
                    self.assertTrue(_remote_probe._is_broad_or_unsafe_workspace_dir(sample, win_home, wsl=False))
                    self.assertEqual(workspace_ctx._decode_structured_workspace_uri(sample, wsl=False), "")
                    self.assertEqual(workspace_ctx._validate_codex_local_cwd(sample, home=win_home, wsl=False), "")
                    self.assertEqual(
                        workspace_codex._validate_codex_rollout_path(
                            sample, sessions_root, "550e8400-e29b-41d4-a716-446655440001", wsl=False
                        ),
                        ("rejected", None),
                    )
                    self.assertEqual(_remote_probe.encode_claude_project_dir(sample, wsl=False), [])
                    self.assertEqual(_remote_probe._decode_agy_cli_workspace_uri(sample, wsl=False), "")
                    self.assertEqual(workspace_agy._decode_agy_uri_or_path(sample, win_home, wsl=False), "")
                    self.assertEqual(
                        workspace_agy._decode_agy_uri_or_path(
                            sample, win_home, keep_remote_sentinel=True, wsl=False
                        ),
                        workspace_agy._AGY_REMOTE_URI_SENTINEL,
                    )
            # Positive control: POSIX OSC 7 hostname file:// URI still normalizes cleanly
            self.assertEqual(
                _remote_probe._normalize_cwd("file://macbook.local/Users/dev/my%20repo/", wsl=False),
                "/Users/dev/my repo",
            )

    def test_windows_broad_directory_denylist_and_safe_workspace_allowlist(self) -> None:
        win_home = Path("C:/Users/Alice")
        custom_home = Path("D:/DevHome")

        blocked = (
            "C:\\",
            "C:/",
            "d:/",
            "file:///C:",
            r"C:\Windows",
            r"c:\windows\System32",
            r"C:\Users",
            r"C:\Users\Alice",
            r"c:\users\bob",
            r"C:\Program Files",
            r"C:\Program Files\Git",
            r"C:\Program Files (x86)",
            r"C:\Program Files (x86)\Common Files",
            r"C:\ProgramData",
            r"C:\ProgramData\Microsoft",
            r"C:\Temp",
            r"C:\$Recycle.Bin",
            r"C:\System Volume Information",
            r"C:relative\path",
            "relative/path",
        )
        for p in blocked:
            with self.subTest(blocked=p):
                self.assertTrue(_remote_probe._is_broad_or_unsafe_workspace_dir(p, win_home, wsl=False))

        # Custom home matched case-insensitively
        self.assertTrue(_remote_probe._is_broad_or_unsafe_workspace_dir(r"d:\devhome", custom_home, wsl=False))

        allowed = (
            r"C:\repos\my-app",
            "C:/repos/my-app",
            "file:///c%3A/repos/my-app",
            r"D:\work\service",
            r"C:\Users\Alice\repos\my-app",
            r"D:\DevHome\projects\voice",
        )
        for p in allowed:
            with self.subTest(allowed=p):
                self.assertFalse(_remote_probe._is_broad_or_unsafe_workspace_dir(p, win_home, wsl=False))
                # WSL host still blocks all Windows drive paths as slow mounts
                self.assertTrue(_remote_probe._is_broad_or_unsafe_workspace_dir(p, win_home, wsl=True))

    def test_claude_project_dir_encoding_and_agy_sql_like_patterns(self) -> None:
        encoded = _remote_probe.encode_claude_project_dir(r"c:\Users\Alice\repos\my-app", wsl=False)
        self.assertIn("C--Users-Alice-repos-my-app", encoded)
        self.assertIn("c--Users-Alice-repos-my-app", encoded)

        pats = _remote_probe._build_agy_workspace_like_patterns(r"C:\repos\my-app", wsl=False)
        self.assertTrue(any(p.startswith("%/") for p in pats))
        self.assertTrue(any("\\\\\\\\" in p for p in pats))

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t (id TEXT, workspace_uris TEXT)")
            conn.executemany(
                "INSERT INTO t VALUES (?, ?)",
                [
                    ("win_raw", json.dumps([r"C:\repos\my-app"])),
                    ("win_slash", json.dumps(["file:///c%3A/repos/my-app"])),
                    ("win_trail", json.dumps(["C:\\repos\\my-app\\"])),
                    ("sibling", json.dumps([r"C:\repos\my-app-2"])),
                ],
            )
            where = " OR ".join("workspace_uris LIKE ? ESCAPE '\\'" for _ in pats)
            hits = {r[0] for r in conn.execute(f"SELECT id FROM t WHERE {where}", tuple(pats)).fetchall()}
            self.assertEqual(hits, {"win_raw", "win_slash", "win_trail"})
        finally:
            conn.close()


class TestSqliteWalReadonlyAndReparseGuards(unittest.TestCase):
    """Real SQLite WAL read-only safety and Windows reparse-point / junction rejection."""

    def test_open_readonly_sqlite_reads_live_wal_without_mutating_db(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2a-wal-") as td:
            db_path = Path(td) / "sub" / "state.db"
            writer = _create_wal_sqlite(
                db_path,
                "CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT); INSERT INTO items VALUES ('a', '1');",
                "INSERT INTO items VALUES ('b', '2');",
            )
            try:
                wal_path = Path(f"{db_path}-wal")
                self.assertTrue(wal_path.exists())
                self.assertGreater(wal_path.stat().st_size, 0)
                with workspace_ctx.open_readonly_sqlite(db_path, wsl=False) as ro:
                    self.assertIsNotNone(ro)
                    assert ro is not None
                    self.assertEqual(str(ro.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
                    rows = dict(ro.execute("SELECT k, v FROM items").fetchall())
                    self.assertEqual(rows, {"a": "1", "b": "2"})
                    with self.assertRaises(sqlite3.OperationalError):
                        ro.execute("INSERT INTO items VALUES ('c', '3')")
            finally:
                writer.close()

    def test_open_readonly_sqlite_rejects_reparse_db_parent_wal_and_unc(self) -> None:
        with (
            mock.patch.object(workspace_ctx.os, "lstat", side_effect=AssertionError("unexpected lstat on UNC")),
            mock.patch.object(workspace_ctx.sqlite3, "connect", side_effect=AssertionError("unexpected connect on UNC")),
        ):
            for unc_db in (
                Path(r"\\server\share\db.sqlite"),
                Path(r"/\server/share/db.sqlite"),
                Path(r"\/server\share\db.sqlite"),
            ):
                self.assertIsNone(workspace_ctx._open_readonly_sqlite(unc_db, wsl=False))

        with tempfile.TemporaryDirectory(prefix="avi-m2a-reparse-") as td:
            sub = Path(td) / "sqlite"
            db_path = sub / "codex.db"
            writer = _create_wal_sqlite(
                db_path,
                "CREATE TABLE t (x INT); INSERT INTO t VALUES (1);",
                "INSERT INTO t VALUES (2);",
            )
            try:
                wal_path = Path(f"{db_path}-wal")
                shm_path = Path(f"{db_path}-shm")
                self.assertTrue(wal_path.exists() and wal_path.stat().st_size > 0)
                if not shm_path.exists():
                    shm_path.write_bytes(b"")
                real_lstat = os.lstat

                def _make_fake_lstat(target_path: Path, *, is_dir: bool, tag: int, seen_out: list[str]):
                    target_str = os.fspath(target_path)

                    def _fake(p: object) -> object:
                        p_str = os.fspath(p)  # type: ignore[arg-type]
                        seen_out.append(p_str)
                        if p_str == target_str:
                            mode = (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o600)
                            return SimpleNamespace(st_mode=mode, st_reparse_tag=tag)
                        return real_lstat(p)  # type: ignore[arg-type]

                    return _fake

                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(workspace_ctx.sqlite3, "connect", side_effect=AssertionError("connect must not run")),
                ):
                    # 1) DB itself is a Windows symlink reparse point
                    seen_db: list[str] = []
                    with mock.patch.object(
                        workspace_ctx.os, "lstat", side_effect=_make_fake_lstat(db_path, is_dir=False, tag=0xA000000C, seen_out=seen_db)
                    ):
                        self.assertIsNone(workspace_ctx._open_readonly_sqlite(db_path, wsl=False))
                    self.assertNotIn(str(wal_path), seen_db)
                    self.assertNotIn(str(shm_path), seen_db)

                    # 2) DB parent dir is an NTFS junction -> MUST reject before touching codex.db or sidecars
                    seen_parent: list[str] = []
                    with mock.patch.object(
                        workspace_ctx.os, "lstat", side_effect=_make_fake_lstat(sub, is_dir=True, tag=0xA0000003, seen_out=seen_parent)
                    ):
                        self.assertIsNone(workspace_ctx._open_readonly_sqlite(db_path, wsl=False))
                    self.assertEqual(seen_parent, [os.fspath(sub)])
                    self.assertNotIn(os.fspath(db_path), seen_parent)
                    self.assertNotIn(os.fspath(wal_path), seen_parent)
                    self.assertNotIn(os.fspath(shm_path), seen_parent)

                    # 3) Sidecar -wal file is a Windows symlink reparse point
                    seen_wal: list[str] = []
                    with mock.patch.object(
                        workspace_ctx.os, "lstat", side_effect=_make_fake_lstat(wal_path, is_dir=False, tag=0xA000000C, seen_out=seen_wal)
                    ):
                        self.assertIsNone(workspace_ctx._open_readonly_sqlite(db_path, wsl=False))
                    self.assertNotIn(os.fspath(shm_path), seen_wal)

                    # 4) Sidecar -shm file is a Windows symlink reparse point
                    seen_shm: list[str] = []
                    with mock.patch.object(
                        workspace_ctx.os, "lstat", side_effect=_make_fake_lstat(shm_path, is_dir=False, tag=0xA000000C, seen_out=seen_shm)
                    ):
                        self.assertIsNone(workspace_ctx._open_readonly_sqlite(db_path, wsl=False))
                    self.assertIn(os.fspath(shm_path), seen_shm)
            finally:
                writer.close()


class TestIdeRoutingAndHiddenGitSubprocess(unittest.TestCase):
    """Non-WSL host refusal of WSL remote IDE windows, tilde/UNC handling, and hidden git calls."""

    def test_non_wsl_host_refuses_wsl_remote_ide_and_unc_explicit_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2a-ide-") as td:
            home = Path(td) / "home"
            proj = home / "repos" / "my-proj"
            (proj / ".git").mkdir(parents=True)

            # [WSL: Ubuntu] IDE window MUST be rejected on non-WSL hosts (e.g. native Windows / macOS)
            wsl_ide_win = ForegroundWindow(1, "Code.exe", "main.py — my-proj [WSL: Ubuntu] — Visual Studio Code")
            self.assertEqual(workspace_ctx.resolve_ide_workspace_cwd(wsl_ide_win, home=home, wsl=False), "")
            # Same window still binds on a real WSL2 host (non-vacuous positive control on both POSIX & Windows)
            if not _os_compat.is_windows():
                expected_wsl = _remote_probe._safe_realpath(str(proj), wsl=True)
                self.assertTrue(expected_wsl)
                self.assertEqual(
                    workspace_ctx.resolve_ide_workspace_cwd(wsl_ide_win, home=home, wsl=True),
                    expected_wsl,
                )
            with (
                mock.patch.object(
                    workspace_ctx,
                    "_resolve_safe_local_dir",
                    side_effect=lambda p, *, wsl: "/home/dev/repos/my-proj"
                    if p.replace("\\", "/") == "/home/dev/repos/my-proj"
                    else "",
                ),
                mock.patch.object(
                    workspace_ctx,
                    "_has_git_marker",
                    side_effect=lambda d: d == "/home/dev/repos/my-proj",
                ),
                mock.patch.object(
                    workspace_ctx.os,
                    "stat",
                    side_effect=lambda p, *a, **kw: SimpleNamespace(st_dev=1, st_ino=42),
                ),
            ):
                self.assertEqual(
                    workspace_ctx.resolve_ide_workspace_cwd(wsl_ide_win, home=Path("/home/dev"), wsl=True),
                    "/home/dev/repos/my-proj",
                )

            # Positive control: local window without UNC document resolves to local same-named project
            local_ide_win = ForegroundWindow(2, "Code.exe", "main.py — my-proj — Visual Studio Code")
            expected_local = _remote_probe._safe_realpath(str(proj), wsl=False)
            self.assertTrue(expected_local)
            self.assertEqual(workspace_ctx.resolve_ide_workspace_cwd(local_ide_win, home=home, wsl=False), expected_local)

            # P1-3: UNC/device documents MUST fail closed and NEVER fall back to local same-named project
            for unc_doc in (
                "file://server/share/my-proj/main.py",
                "file:////server/share/my-proj/main.py",
                "file:///%5Cserver/share/my-proj/main.py",
                r"\\server\share\my-proj\main.py",
                r"/\server/share/my-proj/main.py",
                r"\/server\share\my-proj\main.py",
            ):
                with self.subTest(unc_doc=unc_doc):
                    unc_doc_win = ForegroundWindow(
                        2,
                        "Code.exe",
                        "main.py — my-proj — Visual Studio Code",
                        document=unc_doc,
                    )
                    self.assertEqual(workspace_ctx.resolve_ide_workspace_cwd(unc_doc_win, home=home, wsl=False), "")

            # vscode-remote://wsl+... AXDocument on non-WSL host MUST fail closed (never guess local folder)
            doc_wsl_win = ForegroundWindow(
                2,
                "Code.exe",
                "main.py — my-proj — Visual Studio Code",
                document="vscode-remote://wsl+Ubuntu/home/me/repos/my-proj/main.py",
            )
            self.assertEqual(workspace_ctx.resolve_ide_workspace_cwd(doc_wsl_win, home=home, wsl=False), "")

            # JetBrains explicit ~\repos\my-proj resolves cleanly; UNC explicit path is rejected
            jb_tilde = ForegroundWindow(3, "pycharm64.exe", r"my-proj – [~\repos\my-proj] – app.py")
            self.assertEqual(
                workspace_ctx.resolve_ide_workspace_cwd(jb_tilde, home=home, wsl=False),
                _remote_probe._safe_realpath(str(proj), wsl=False),
            )
            jb_unc = ForegroundWindow(4, "pycharm64.exe", r"my-proj – [\\server\share\my-proj] – app.py")
            self.assertEqual(workspace_ctx.resolve_ide_workspace_cwd(jb_unc, home=home, wsl=False), "")

    def test_git_subprocesses_pass_hidden_subprocess_kwargs_on_windows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2a-git-") as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            seen_kwargs: list[dict[str, object]] = []

            def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
                seen_kwargs.append(dict(kwargs))
                if "ls-files" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, b"src/app.py\x00README.md\x00", b"")
                if "log" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, b"src/app.py\x00", b"")
                return subprocess.CompletedProcess(cmd, 0, b" M src/app.py\n", b"")

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(workspace_ctx.subprocess, "run", side_effect=_fake_run),
            ):
                files, _skills = workspace_ctx.read_repo_structure(str(repo), wsl=False)
                status, hotwords = workspace_ctx.read_git_status_summary(str(repo), wsl=False)

            self.assertTrue(files)
            self.assertIn("src/app.py", status)
            self.assertIn("app.py", hotwords)
            self.assertEqual(len(seen_kwargs), 3)
            for kw in seen_kwargs:
                self.assertEqual(kw.get("creationflags"), _os_compat._CREATE_NO_WINDOW)


class TestNativeWindowsDesktopAppsRouting(unittest.TestCase):
    """Native Windows data roots and read-only session routing for Claude, Codex, and Antigravity."""

    def test_claude_desktop_data_roots_posix_and_mocked_windows_with_msix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2a-clroots-") as td:
            root = Path(td)
            home = root / "Users" / "Alice"
            appdata = home / "AppData" / "Roaming"
            local_app = home / "AppData" / "Local"
            msix_claude = local_app / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache" / "Roaming" / "Claude"
            msix_claude.mkdir(parents=True)
            (local_app / "Packages" / "OtherApp_123").mkdir(parents=True)

            with mock.patch.object(_os_compat, "is_windows", return_value=False):
                posix_roots = _os_compat.claude_desktop_data_roots(home, {})
                self.assertEqual(
                    posix_roots,
                    (
                        home / "Library" / "Application Support" / "Claude",
                        home / "Library" / "Application Support" / "Claude-3p",
                    ),
                )

            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                win_roots = _os_compat.claude_desktop_data_roots(
                    home,
                    {"APPDATA": str(appdata), "LOCALAPPDATA": str(local_app)},
                )
                self.assertEqual(
                    win_roots,
                    (appdata / "Claude", appdata / "Claude-3p", msix_claude),
                )
                # UNC %APPDATA% must be ignored, falling back to home/AppData/Roaming
                unc_roots = _os_compat.claude_desktop_data_roots(
                    home,
                    {"APPDATA": r"\\fileserver\roaming", "LOCALAPPDATA": r"\\fileserver\local"},
                )
                self.assertEqual(unc_roots[:2], (appdata / "Claude", appdata / "Claude-3p"))
                self.assertFalse(any(str(p).startswith("\\\\") for p in unc_roots))

                # P2-3: >128 unrelated Store packages yielded BEFORE Claude_* must never hide MSIX root
                pkgs_root = local_app / "Packages"
                for i in range(135):
                    (pkgs_root / f"Microsoft.UnrelatedPkg_{i:03d}").mkdir(exist_ok=True)
                orig_scandir = _os_compat.os.scandir

                def _ordered_scandir(path: str | os.PathLike[str] = "."):
                    if os.fspath(path) == str(pkgs_root):
                        with orig_scandir(path) as it:
                            entries = sorted(
                                it,
                                key=lambda e: (1 if e.name.lower().startswith("claude_") else 0, e.name),
                            )

                        class _OrderedScan:
                            def __enter__(self):
                                return iter(entries)

                            def __exit__(self, *_exc: object) -> bool:
                                return False

                        return _OrderedScan()
                    return orig_scandir(path)

                with mock.patch.object(_os_compat.os, "scandir", side_effect=_ordered_scandir):
                    many_roots = _os_compat.claude_desktop_data_roots(
                        home,
                        {"APPDATA": str(appdata), "LOCALAPPDATA": str(local_app)},
                    )
                self.assertIn(msix_claude, many_roots)

                # P1-2: UNC home/env triggers ZERO filesystem calls (lstat/scandir)
                with (
                    mock.patch.object(_os_compat.os, "lstat", side_effect=AssertionError("unexpected lstat on UNC home")),
                    mock.patch.object(_os_compat.os, "scandir", side_effect=AssertionError("unexpected scandir on UNC home")),
                ):
                    for unc_home in (
                        Path(r"\\fileserver\users\Alice"),
                        Path(r"/\fileserver/users/Alice"),
                        Path(r"\/fileserver\users\Alice"),
                    ):
                        self.assertEqual(
                            _os_compat.claude_desktop_data_roots(
                                unc_home,
                                {"APPDATA": r"\\fileserver\roaming", "LOCALAPPDATA": r"\/fileserver\local"},
                            ),
                            (),
                        )
                        dirs, had_err = workspace_claude._iter_claude_account_dirs(
                            unc_home, "claude-code-sessions", wsl=False, env={}
                        )
                        self.assertEqual(dirs, [])
                        self.assertFalse(had_err)

                # P1-2: reparse-link Claude root must NOT probe child subdir
                reparse_root = appdata / "Claude"
                reparse_root.mkdir(parents=True, exist_ok=True)
                seen_claude_lstats: list[str] = []
                real_lstat = os.lstat

                def _fake_claude_lstat(p: object) -> object:
                    p_str = os.fspath(p)  # type: ignore[arg-type]
                    seen_claude_lstats.append(p_str)
                    if p_str == os.fspath(reparse_root):
                        return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003)
                    return real_lstat(p)  # type: ignore[arg-type]

                with mock.patch.object(workspace_claude.os, "lstat", side_effect=_fake_claude_lstat):
                    workspace_claude._iter_claude_account_dirs(
                        home, "claude-code-sessions", wsl=False, env={"APPDATA": str(appdata), "LOCALAPPDATA": str(local_app)}
                    )
                self.assertIn(os.fspath(reparse_root), seen_claude_lstats)
                self.assertNotIn(os.fspath(reparse_root / "claude-code-sessions"), seen_claude_lstats)

            # P1-2 on POSIX: UNC home also returns empty tuple with zero FS access
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=False),
                mock.patch.object(_os_compat.os, "lstat", side_effect=AssertionError("unexpected lstat")),
            ):
                self.assertEqual(_os_compat.claude_desktop_data_roots(Path("//server/share/home"), {}), ())

    def test_claude_cowork_windows_case_folded_folder_keys_and_conflicts(self) -> None:
        win_home = Path("C:/Users/Alice")
        with mock.patch.object(
            workspace_claude,
            "_validate_codex_local_cwd",
            side_effect=lambda raw, **kw: "C:/Repos/App"
            if raw.replace("\\", "/").lower() in ("c:/repos/app", "file:///c%3a/repos/app")
            else "",
        ):
            # P2-2: dict resolvedFolderKinds with file:///c%3A/repos/app matches C:\Repos\App
            valid, unres, non_local, malformed = workspace_claude._extract_cowork_folders_detailed(
                [r"C:\Repos\App"],
                {"file:///c%3A/repos/app": "local"},
                home=win_home,
                wsl=False,
            )
            self.assertFalse(malformed)
            self.assertEqual(valid, ("C:/Repos/App",))
            self.assertEqual(unres, ())
            self.assertEqual(non_local, ())

            # P2-2: list-of-mappings resolvedFolderKinds matches case-insensitively and dedups
            valid2, unres2, non_local2, malformed2 = workspace_claude._extract_cowork_folders_detailed(
                [r"C:\Repos\App", "file:///c%3A/repos/app"],
                [{"path": "file:///c%3A/repos/app", "kind": "local"}],
                home=win_home,
                wsl=False,
            )
            self.assertFalse(malformed2)
            self.assertEqual(valid2, ("C:/Repos/App",))
            self.assertEqual(unres2, ())
            self.assertEqual(non_local2, ())

            # Conflicting kinds across different casings MUST still fail closed (malformed=True)
            valid_c, _unres_c, _nl_c, malformed_c = workspace_claude._extract_cowork_folders_detailed(
                [r"C:\Repos\App"],
                {r"C:\Repos\App": "local", "file:///c%3A/repos/app": "remote"},
                home=win_home,
                wsl=False,
            )
            self.assertTrue(malformed_c)
            self.assertEqual(valid_c, ())

            # Non-local URI preserves host info and normalizes cleanly
            valid_nl, unres_nl, non_local_nl, malformed_nl = workspace_claude._extract_cowork_folders_detailed(
                ["ssh://Host.Local/srv/App/"],
                {"ssh://host.local/srv/App": "remote"},
                home=win_home,
                wsl=False,
            )
            self.assertFalse(malformed_nl)
            self.assertEqual(valid_nl, ())
            self.assertEqual(unres_nl, ())
            self.assertEqual(non_local_nl, ("ssh://host.local/srv/App",))

    def test_claude_desktop_windows_code_cowork_and_security_guards_without_getuid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2a-claude-") as td:
            root = Path(td)
            home = root / "home"
            appdata = root / "roaming"
            repo = home / "repos" / "alpha-app"
            repo.mkdir(parents=True)

            # 1) Claude Code session under %APPDATA%\Claude\claude-code-sessions
            code_local_id = "local_11111111-2222-3333-4444-555555555555"
            cli_sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            code_acct = appdata / "Claude" / "claude-code-sessions" / "org1" / "acct1"
            code_acct.mkdir(parents=True)
            (code_acct / f"{code_local_id}.json").write_text(
                json.dumps(
                    {
                        "sessionId": code_local_id,
                        "cliSessionId": cli_sid,
                        "title": "Refactor Win Bridge",
                        "startedFromEnvironmentId": "local",
                        "cwd": str(repo),
                        "lastFocusedAt": "2026-12-18T10:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            enc_dir = _remote_probe.encode_claude_project_dir(str(repo), wsl=False)[0]
            tp_dir = home / ".claude" / "projects" / enc_dir
            tp_dir.mkdir(parents=True)
            tp_file = tp_dir / f"{cli_sid}.jsonl"
            tp_file.write_text(
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": cli_sid,
                        "message": {"role": "user", "content": "Refactor Windows bridge"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            # 2) Cowork session with audit.jsonl under %APPDATA%\Claude\local-agent-mode-sessions
            cowork_local_id = "local_66666666-7777-8888-9999-aaaaaaaaaaaa"
            cowork_acct = appdata / "Claude" / "local-agent-mode-sessions" / "org1" / "acct1"
            cowork_dir = cowork_acct / cowork_local_id[len("local_") : len("local_") + 8]
            cowork_dir.mkdir(parents=True)
            (cowork_acct / f"{cowork_local_id}.json").write_text(
                json.dumps(
                    {
                        "sessionId": cowork_local_id,
                        "title": "Windows Cowork Audit",
                        "userSelectedFolders": [str(repo)],
                        "resolvedFolderKinds": {str(repo): "local"},
                        "lastActivityAt": "2026-12-18T10:01:00Z",
                    }
                ),
                encoding="utf-8",
            )
            (cowork_dir / "audit.jsonl").write_text(
                json.dumps(
                    {
                        "type": "user",
                        "session_id": "cw-sid-001",
                        "message": {"role": "user", "content": "Review Windows notes"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            # Only USERPROFILE + APPDATA (no HOME!) to verify resolve_env_home + claude_desktop_data_roots
            win_env = {"USERPROFILE": str(home), "APPDATA": str(appdata)}
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                _without_os_getuid(),
            ):
                m_code = workspace_claude.resolve_claude_desktop_session_by_title(
                    "Refactor Win Bridge - Claude Code [Administrator]",
                    wsl=False,
                    env=win_env,
                )
                self.assertIsNotNone(m_code)
                assert m_code is not None
                self.assertEqual(m_code.matched_by, "claude_desktop_code")
                self.assertEqual(m_code.session_id, cli_sid)

                m_cowork = workspace_claude.resolve_claude_desktop_session_by_title(
                    "Windows Cowork Audit - Claude",
                    page_url=f"app://localhost/cowork/{cowork_local_id}",
                    wsl=False,
                    env=win_env,
                )
                self.assertIsNotNone(m_cowork)
                assert m_cowork is not None
                self.assertEqual(m_cowork.matched_by, "claude_desktop_cowork")
                self.assertEqual(m_cowork.session_id, "cw-sid-001")

                # Bare " - Claude" without page_url stays fail-closed
                self.assertIsNone(
                    workspace_claude.resolve_claude_desktop_session_by_title(
                        "Windows Cowork Audit - Claude",
                        wsl=False,
                        env=win_env,
                    )
                )

            # Non-owner NTFS SID rejects both metadata and transcripts
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=False),
                _without_os_getuid(),
            ):
                self.assertIsNone(
                    workspace_claude.resolve_claude_desktop_session_by_title(
                        "Refactor Win Bridge - Claude Code",
                        page_url=f"app://localhost/code/{code_local_id}",
                        wsl=False,
                        env=win_env,
                    )
                )

    def test_codex_desktop_windows_wal_and_unc_reparse_rejection_without_getuid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2a-codex-") as td:
            root = Path(td)
            home = root / "home"
            repo = home / "repos" / "codex-app"
            repo.mkdir(parents=True)
            codex_dir = home / ".codex"
            sessions_day = codex_dir / "sessions" / "2026" / "12" / "18"
            sessions_day.mkdir(parents=True)

            tid_ok = "550e8400-e29b-41d4-a716-446655440001"
            rollout_ok = sessions_day / f"rollout-2026-12-18-{tid_ok}.jsonl"
            rollout_ok.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": tid_ok, "source": "cli", "cwd": str(repo)}})
                + "\n"
                + json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            tid_unc = "550e8400-e29b-41d4-a716-446655440002"
            # Give tid_unc a real valid rollout so rejection proves UNC cwd filtering (not missing transcript)
            rollout_unc = sessions_day / f"rollout-2026-12-18-{tid_unc}.jsonl"
            rollout_unc.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": tid_unc, "source": "cli", "cwd": r"\\server\share\repo"}})
                + "\n"
                + json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "unc trap"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            db_path = codex_dir / "sqlite" / "codex.db"
            writer = _create_wal_sqlite(
                db_path,
                """
                CREATE TABLE local_thread_catalog (
                    thread_id TEXT, display_title TEXT, source_kind TEXT,
                    host_id TEXT, cwd TEXT, missing_candidate INT,
                    source_recency_at TEXT, updated_at TEXT
                );
                """,
                f"""
                INSERT INTO local_thread_catalog VALUES (
                    '{tid_ok}', 'Windows Codex Local Task', 'codex', 'local', '{repo}', 0,
                    '2026-12-18T10:00:00Z', '2026-12-18T10:00:00Z'
                );
                INSERT INTO local_thread_catalog VALUES (
                    '{tid_unc}', 'Windows UNC Trap', 'codex', 'local', '\\\\server\\share\\repo', 0,
                    '2026-12-18T10:01:00Z', '2026-12-18T10:01:00Z'
                );
                """,
            )
            win_env = {"USERPROFILE": str(home)}
            try:
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    _without_os_getuid(),
                ):
                    hit = workspace_codex.resolve_codex_desktop_session_by_title(
                        "Windows Codex Local Task - Codex",
                        wsl=False,
                        env=win_env,
                    )
                    self.assertIsNotNone(hit)
                    assert hit is not None
                    self.assertEqual(hit.matched_by, "codex_desktop_db")
                    self.assertEqual(hit.session_id, tid_ok)

                    # UNC cwd in DB fails closed
                    self.assertIsNone(
                        workspace_codex.resolve_codex_desktop_session_by_title(
                            "Windows UNC Trap - Codex",
                            wsl=False,
                            env=win_env,
                        )
                    )

                    # _remote_probe transcript validator & JSONL cleaner work without os.getuid
                    safe_tp = _remote_probe._resolve_safe_transcript_path("codex", rollout_ok, home, wsl=False)
                    self.assertTrue(safe_tp)
                    turns, _cwd, _comp = _remote_probe._clean_jsonl_file("codex", safe_tp, home=home, wsl=False)
                    self.assertTrue(turns)

                    # Non-owner rollout fails closed
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=False),
                    _without_os_getuid(),
                ):
                    self.assertIsNone(
                        workspace_codex.resolve_codex_desktop_session_by_title(
                            "Windows Codex Local Task - Codex",
                            wsl=False,
                            env=win_env,
                        )
                    )

                # P1-2: if .codex/sqlite is an NTFS junction, NEVER touch codex.db and NEVER fall back to state_5.sqlite
                state_db_path = codex_dir / "state_5.sqlite"
                state_writer = _create_wal_sqlite(
                    state_db_path,
                    """
                    CREATE TABLE threads (
                        id TEXT, title TEXT, cwd TEXT, rollout_path TEXT,
                        originator TEXT, archived INT, updated_at INT
                    );
                    """,
                    f"""
                    INSERT INTO threads VALUES (
                        '{tid_ok}', 'Windows Codex Local Task', '{repo}', '{rollout_ok}',
                        'Codex Desktop', 0, 1797588000
                    );
                    """,
                )
                try:
                    real_lstat = os.lstat
                    seen_codex_lstats: list[str] = []
                    sqlite_dir_real = Path(os.path.realpath(codex_dir)) / "sqlite"
                    db_path_real = sqlite_dir_real / "codex.db"

                    def _fake_codex_lstat(p: object) -> object:
                        p_str = os.fspath(p)  # type: ignore[arg-type]
                        seen_codex_lstats.append(p_str)
                        if p_str == os.fspath(sqlite_dir_real):
                            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003)
                        return real_lstat(p)  # type: ignore[arg-type]

                    with (
                        mock.patch.object(_os_compat, "is_windows", return_value=True),
                        mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                        mock.patch.object(workspace_codex.os, "lstat", side_effect=_fake_codex_lstat),
                        _without_os_getuid(),
                    ):
                        self.assertIsNone(
                            workspace_codex.resolve_codex_desktop_session_by_title(
                                "Windows Codex Local Task - Codex",
                                wsl=False,
                                env=win_env,
                            )
                        )
                    self.assertIn(os.fspath(sqlite_dir_real), seen_codex_lstats)
                    self.assertNotIn(os.fspath(db_path_real), seen_codex_lstats)
                finally:
                    state_writer.close()
            finally:
                writer.close()

    def test_antigravity_windows_paths_noise_db_and_prior_without_getuid(self) -> None:
        win_home = Path("C:/Users/Alice")
        # URI/path decoding & metadata block extraction on Windows paths
        self.assertEqual(
            workspace_agy._decode_agy_uri_or_path("file:///c%3A/Repos/App/main.py#L12", win_home, strip_prose=True, wsl=False),
            "C:/Repos/App/main.py",
        )
        self.assertEqual(
            workspace_agy._decode_agy_uri_or_path(r"c:\Repos\App\main.py", win_home, wsl=False),
            "C:/Repos/App/main.py",
        )
        meta_paths = workspace_agy._extract_paths_from_metadata_block(
            r"Active Document: C:\Repos\App\src\core.py and file:///c%3A/Repos/App/README.md",
            win_home,
            wsl=False,
        )
        self.assertEqual(meta_paths, ["C:/Repos/App/README.md", "C:/Repos/App/src/core.py"])

        # Noise classification for Windows system & home metadata paths vs real workspaces
        self.assertTrue(workspace_agy._is_agy_noise_path(r"C:\Users\Alice\.gemini\antigravity\brain\c1\note.md", win_home))
        self.assertTrue(workspace_agy._is_agy_noise_path(r"C:\Users\Alice\AppData\Local\Temp\foo.txt", win_home))
        self.assertTrue(workspace_agy._is_agy_noise_path(r"C:\Windows\System32\cmd.exe", win_home))
        self.assertTrue(workspace_agy._is_agy_noise_path(r"C:\Program Files\Git\bin\git.exe", win_home))
        self.assertFalse(workspace_agy._is_agy_noise_path(r"C:\Users\Alice\repos\my-app\main.py", win_home))
        self.assertFalse(workspace_agy._is_agy_noise_path(r"C:\repos\my-app\main.py", win_home))

        # End-to-end DB title routing + legacy brain prior discovery without os.getuid() (regression for line 1364)
        with tempfile.TemporaryDirectory(prefix="avi-m2a-agy-") as td:
            root = Path(td)
            home = root / "home"
            repo = home / "repos" / "agy-proj"
            repo.mkdir(parents=True)
            agy_root = home / ".gemini" / "antigravity"

            body_pad = " ".join(f"segment_{i}_windows_routing_evidence" for i in range(45))
            cid_db = "cid-db-win-1"
            logs_db = agy_root / "brain" / cid_db / ".system_generated" / "logs"
            logs_db.mkdir(parents=True)
            (logs_db / "transcript.jsonl").write_text(
                json.dumps(
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": f"Inspect Windows WAL routing and readonly SQLite cursor behavior. {body_pad}",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": f"Verified WAL mode readonly URI and Windows NTFS owner SID guard. {body_pad}",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            cid_legacy = "cid-legacy-win-2"
            logs_leg = agy_root / "brain" / cid_legacy / ".system_generated" / "logs"
            logs_leg.mkdir(parents=True)
            (logs_leg / "transcript.jsonl").write_text(
                json.dumps(
                    {
                        "source": "SYSTEM",
                        "content": f"Active Workspaces:\n- {repo}\nCommand Working Directory: {repo}\n",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": f"Prior legacy turn one checking Antigravity Windows path matching. {body_pad}",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": f"Legacy reply one confirming exact workspace evidence matching. {body_pad}",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            db_path = agy_root / "conversation_summaries.db"
            writer = _create_wal_sqlite(
                db_path,
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT, title TEXT, workspace_uris TEXT,
                    source TEXT, parent_conversation_id TEXT, nesting_depth INT,
                    agent_name TEXT, last_modified_time TEXT
                );
                """,
                f"""
                INSERT INTO conversation_summaries VALUES (
                    '{cid_db}', 'Windows Antigravity WAL Chat', '{json.dumps([repo.as_uri()])}',
                    'CORTEX_TRAJECTORY_SOURCE_IDE', '', 0, 'antigravity', '2026-12-18T10:05:00Z'
                );
                """,
            )
            win_env = {"USERPROFILE": str(home)}
            try:
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    _without_os_getuid(),
                ):
                    m_title = workspace_agy.resolve_antigravity_ide_session_by_title(
                        "Windows Antigravity WAL Chat",
                        wsl=False,
                        env=win_env,
                    )
                    self.assertIsNotNone(m_title)
                    assert m_title is not None
                    self.assertEqual(m_title.matched_by, "ide_db_title")
                    self.assertEqual(m_title.session_id, cid_db)

                    m_brain = workspace_agy.resolve_antigravity_ide_session(
                        str(repo),
                        home=home,
                        wsl=False,
                        env=win_env,
                    )
                    self.assertIsNotNone(m_brain)
                    assert m_brain is not None
                    self.assertEqual(m_brain.matched_by, "ide_brain")
                    self.assertEqual(m_brain.session_id, cid_legacy)

                    priors = workspace_agy.discover_antigravity_ide_prior_sessions(
                        str(repo),
                        home=home,
                        wsl=False,
                        env=win_env,
                    )
                    prior_sids = {p["session_id"] for p in priors}
                    self.assertIn(cid_db, prior_sids)
                    self.assertIn(cid_legacy, prior_sids)

                # Non-owner blocks both DB-matched and legacy brain priors
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=False),
                    _without_os_getuid(),
                ):
                    priors_denied = workspace_agy.discover_antigravity_ide_prior_sessions(
                        str(repo),
                        home=home,
                        wsl=False,
                        env=win_env,
                    )
                    self.assertEqual(priors_denied, [])
            finally:
                writer.close()

    def test_antigravity_p1_mixed_ws_space_paths_zero_touch_and_p2_bare_drive_db(self) -> None:
        win_home = Path("C:/Users/Alice")

        # P1-5: Windows paths with spaces must not be truncated to a shorter sibling workspace
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                "<ADDITIONAL_METADATA>\nActive Document: C:\\repos\\alpha beta\\main.py\n</ADDITIONAL_METADATA>",
                win_home,
                wsl=False,
            ),
            ["C:/repos/alpha beta/main.py"],
        )
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                'Editing "C:\\repos\\alpha beta\\main.py" and `D:\\work space\\sub\\lib.ts`',
                win_home,
                wsl=False,
            ),
            ["C:/repos/alpha beta/main.py", "D:/work space/sub/lib.ts"],
        )
        # Ambiguous unquoted inline prose with spaces MUST be dropped, never truncated to C:/repos/alpha
        for ambiguous in (
            r"See C:\repos\alpha beta\main.py please",
            r"See C:\repos\alpha beta in editor",
            "See C:/repos/alpha beta/main.py please",
        ):
            with self.subTest(ambiguous=ambiguous):
                self.assertEqual(
                    workspace_agy._extract_paths_from_metadata_block(ambiguous, win_home, wsl=False),
                    [],
                )

        # Classification under Windows semantics must treat C:/repos/alpha beta/main.py as "other" for C:/repos/alpha
        ev_space = workspace_agy._AgyIdeEvidence(
            ws_uris=(),
            sys_cwds=(),
            l2_paths=tuple(
                workspace_agy._extract_paths_from_metadata_block(
                    r"Active Document: C:\repos\alpha beta\main.py", win_home, wsl=False
                )
            ),
            l3_paths=(),
        )
        with mock.patch.object(
            workspace_agy,
            "_canonical_evidence_path",
            side_effect=lambda p, *, wsl: "" if p == workspace_agy._AGY_REMOTE_URI_SENTINEL else p,
        ):
            self.assertEqual(
                workspace_agy._classify_agy_evidence_for_workspace(ev_space, "C:/repos/alpha", win_home, wsl=False),
                "other",
            )
            self.assertEqual(
                workspace_agy._classify_agy_evidence_for_workspace(ev_space, "C:/repos/alpha beta", win_home, wsl=False),
                "match",
            )

        # P1-4: Mixed workspaces (WSL /mnt/, Windows drive on WSL, UNC \\ and \/ paths) preserve remote sentinel
        with tempfile.TemporaryDirectory(prefix="avi-m2a-agy-mixed-") as td:
            root = Path(td)
            home = root / "home"
            repo = home / "repos" / "local-proj"
            repo.mkdir(parents=True)
            agy_root = home / ".gemini" / "antigravity"
            body_pad = " ".join(f"mixed_ws_turn_{i}" for i in range(45))

            mixed_cases = (
                ("cid-mixed-wsl-mnt", "file:///mnt/d/Repo", True),
                ("cid-mixed-wsl-drive", r"C:\repo\another", True),
                ("cid-mixed-unc-bs", r"\\server\share\another", False),
                ("cid-mixed-unc-mixed", r"\/server\share\another", False),
            )
            for cid, foreign_ws, use_wsl in mixed_cases:
                if use_wsl and _os_compat.is_windows():
                    # Pure-string/memory verification for WSL slow-mount sentinel runs unconditionally below
                    continue
                case_home = root / f"case_{cid}"
                case_repo = case_home / "repos" / "local-proj"
                case_repo.mkdir(parents=True)
                case_agy = case_home / ".gemini" / "antigravity"
                logs = case_agy / "brain" / cid / ".system_generated" / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                tp = logs / "transcript.jsonl"
                tp.write_text(
                    json.dumps(
                        {
                            "source": "SYSTEM",
                            "content": f"Active Workspaces:\n- {case_repo}\n- {foreign_ws}\n",
                        }
                    )
                    + "\n"
                    + json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"hi {body_pad}"})
                    + "\n"
                    + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"ok {body_pad}"})
                    + "\n",
                    encoding="utf-8",
                )
                safe_ws = _remote_probe._safe_realpath(str(case_repo), wsl=use_wsl)
                self.assertTrue(safe_ws)
                real_lstat = os.lstat

                def _guard_foreign_lstat(p: object, *, _wsl: bool = use_wsl) -> object:
                    ps = os.fspath(p).replace("\\", "/").lower()  # type: ignore[arg-type]
                    if (_wsl and ps.startswith("/mnt/")) or ps.startswith("//server/"):
                        raise AssertionError(f"Unexpected lstat on foreign workspace: {ps}")
                    return real_lstat(p)  # type: ignore[arg-type]

                with mock.patch.object(os, "lstat", side_effect=_guard_foreign_lstat):
                    ev = workspace_agy._load_agy_ide_evidence(
                        case_agy / "brain" / cid, tp, tp.stat(), case_home, wsl=use_wsl, env={"WSL_DISTRO_NAME": "Ubuntu"}
                    )
                    self.assertIn(workspace_agy._AGY_REMOTE_URI_SENTINEL, ev.sys_cwds, msg=cid)
                    self.assertFalse(
                        workspace_agy._agy_ide_evidence_matches_exact_workspace(ev, safe_ws, case_home, wsl=use_wsl),
                        msg=cid,
                    )
                    priors = workspace_agy.discover_antigravity_ide_prior_sessions(
                        str(case_repo), home=case_home, wsl=use_wsl, env={"WSL_DISTRO_NAME": "Ubuntu"}
                    )
                    self.assertNotIn(cid, {p["session_id"] for p in priors}, msg=cid)

            # Unconditional WSL sentinel decode check (runs on both POSIX and Windows)
            for wsl_foreign in ("file:///mnt/d/Repo", "/mnt/d/Repo", r"C:\repo\another", r"\\server\share\another"):
                self.assertEqual(
                    workspace_agy._decode_agy_uri_or_path(
                        wsl_foreign, Path("/home/dev"), keep_remote_sentinel=True, wsl=True
                    ),
                    workspace_agy._AGY_REMOTE_URI_SENTINEL,
                )

            # P1-2: discover_antigravity_ide_prior_sessions with UNC home triggers ZERO FS calls on UNC roots
            real_lstat_agy = os.lstat

            def _deny_unc_lstat(p: object) -> object:
                ps = os.fspath(p)  # type: ignore[arg-type]
                if ps.replace("\\", "/").startswith("//"):
                    raise AssertionError(f"Unexpected lstat on UNC path: {ps}")
                return real_lstat_agy(p)  # type: ignore[arg-type]

            with mock.patch.object(workspace_agy.os, "lstat", side_effect=_deny_unc_lstat):
                self.assertEqual(
                    workspace_agy.discover_antigravity_ide_prior_sessions(
                        str(repo), home=Path(r"\\server\share\Alice"), wsl=False
                    ),
                    [],
                )

            # P2-1: Antigravity desktop DB bare Windows drive path (C:\repos\app) works in title & prior flows
            cid_bare = "cid-bare-drive-1"
            logs_bare = agy_root / "brain" / cid_bare / ".system_generated" / "logs"
            logs_bare.mkdir(parents=True, exist_ok=True)
            (logs_bare / "transcript.jsonl").write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"Bare drive query {body_pad}"})
                + "\n"
                + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"Bare drive answer {body_pad}"})
                + "\n",
                encoding="utf-8",
            )
            db_path = agy_root / "conversation_summaries.db"
            bare_ws_json = json.dumps([r"C:\repos\app"])
            writer = _create_wal_sqlite(
                db_path,
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT, title TEXT, workspace_uris TEXT,
                    source TEXT, parent_conversation_id TEXT, nesting_depth INT,
                    agent_name TEXT, last_modified_time TEXT
                );
                """,
                f"""
                INSERT INTO conversation_summaries VALUES (
                    '{cid_bare}', 'Bare Drive Workspace Chat', '{bare_ws_json}',
                    'CORTEX_TRAJECTORY_SOURCE_IDE', '', 0, 'antigravity', '2026-12-18T10:15:00Z'
                );
                """,
            )
            try:
                orig_resolve_safe = workspace_agy._resolve_safe_local_dir

                def _resolve_with_fake_win_drive(p: str, *, wsl: bool) -> str:
                    if not wsl and p.replace("\\", "/").rstrip("/").lower() == "c:/repos/app":
                        return "C:/repos/app"
                    return orig_resolve_safe(p, wsl=wsl)

                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    mock.patch.object(workspace_agy, "_resolve_safe_local_dir", side_effect=_resolve_with_fake_win_drive),
                    _without_os_getuid(),
                ):
                    m_bare = workspace_agy.resolve_antigravity_ide_session_by_title(
                        "Bare Drive Workspace Chat", home=home, wsl=False, env={}
                    )
                    self.assertIsNotNone(m_bare)
                    assert m_bare is not None
                    self.assertEqual(m_bare.session_id, cid_bare)
                    self.assertEqual(m_bare.cwd, "C:/repos/app")
                    self.assertTrue(m_bare.cold_start_prior_eligible)

                    priors_bare = workspace_agy.discover_antigravity_ide_prior_sessions(
                        r"C:\repos\app", home=home, wsl=False, env={}
                    )
                    self.assertIn(cid_bare, {p["session_id"] for p in priors_bare})
            finally:
                writer.close()

    def test_r2_agy_bare_drive_root_multiline_and_metadata_edge_cases(self) -> None:
        win_home = Path("C:/Users/Alice")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            repo = home / "repos" / "app"
            repo.mkdir(parents=True)

            # P1-2: Bare drive roots (D:\, D:/), POSIX /, and unrecognized bullet before UNC must not truncate evidence
            for idx, (wsl_flag, ws_lines) in enumerate(
                (
                    (False, [str(repo), r"D:\\", r"\\server\share\repo"]),
                    (False, [str(repo), "D:/"]),
                    (False, [str(repo), "/"]),
                    (False, [str(repo), "unrecognized-entry", r"\\server\share\repo"]),
                    (True, [str(repo), r"D:\\", r"\\server\share\repo"]),
                )
            ):
                cid = f"cid-r2-mixed-{idx}"
                cid_dir = home / ".gemini" / "antigravity" / "brain" / cid
                logs_dir = cid_dir / ".system_generated" / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                tp = logs_dir / "transcript.jsonl"
                bullet_block = "\n".join(f"- {item}" for item in ws_lines)
                tp.write_text(
                    json.dumps(
                        {
                            "source": "SYSTEM",
                            "type": "SYSTEM_INFO",
                            "content": f"Active Workspaces:\n{bullet_block}\n",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                ev = workspace_agy._load_agy_ide_evidence(cid_dir, tp, tp.stat(), home, wsl=wsl_flag, env={})
                self.assertFalse(
                    workspace_agy._agy_ide_evidence_matches_exact_workspace(ev, str(repo), home, wsl=wsl_flag),
                    msg=f"case {idx}: wsl={wsl_flag} ws_lines={ws_lines} sys_cwds={ev.sys_cwds}",
                )

        # P1-3: #L anchor only strips real line anchors (#L12, #L12-L34); never truncates alpha#Library or %23Library
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                r"Active Document: C:\repos\alpha#Library\foo.py", win_home, wsl=False
            ),
            ["C:/repos/alpha#Library/foo.py"],
        )
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                "file:///C:/repos/alpha%23Library/main.py", win_home, wsl=False
            ),
            ["C:/repos/alpha#Library/main.py"],
        )
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                "file:///C:/repos/alpha%23L12/main.py#L5-L9", win_home, wsl=False
            ),
            ["C:/repos/alpha#L12/main.py"],
        )
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                r"Active Document: C:\repos\alpha\main.py#L12-L34", win_home, wsl=False
            ),
            ["C:/repos/alpha/main.py"],
        )
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                r"See C:\repos\alpha#Library", win_home, wsl=False
            ),
            [],
        )

        # P1-3: Comma-separated multi-path preserves BOTH paths; ambiguous multi-path or trailing prose drops whole line
        both = workspace_agy._extract_paths_from_metadata_block(
            r"Active Document: C:\repos\alpha beta\main.py, C:\repos\alpha\main.py",
            win_home,
            wsl=False,
        )
        self.assertEqual(both, ["C:/repos/alpha beta/main.py", "C:/repos/alpha/main.py"])
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                r"See C:\repos\alpha beta\main.py and C:\repos\alpha\main.py",
                win_home,
                wsl=False,
            ),
            [],
        )
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                r"Active Document: C:\repos\alpha beta\main.py and more",
                win_home,
                wsl=False,
            ),
            [],
        )
        self.assertEqual(
            workspace_agy._extract_paths_from_metadata_block(
                r"Active Document: C:\repos\alpha beta\main.py (modified)",
                win_home,
                wsl=False,
            ),
            [],
        )

        with mock.patch.object(
            workspace_agy,
            "_canonical_evidence_path",
            side_effect=lambda p, *, wsl: "" if p == workspace_agy._AGY_REMOTE_URI_SENTINEL else p,
        ):
            ev_hash = workspace_agy._AgyIdeEvidence(
                ws_uris=(),
                sys_cwds=(),
                l2_paths=tuple(
                    workspace_agy._extract_paths_from_metadata_block(
                        r"Active Document: C:\repos\alpha#Library\foo.py", win_home, wsl=False
                    )
                ),
                l3_paths=(),
            )
            self.assertEqual(
                workspace_agy._classify_agy_evidence_for_workspace(ev_hash, "C:/repos/alpha", win_home, wsl=False),
                "other",
            )
            ev_pair = workspace_agy._AgyIdeEvidence(ws_uris=(), sys_cwds=(), l2_paths=tuple(both), l3_paths=())
            self.assertEqual(
                workspace_agy._classify_agy_evidence_for_workspace(ev_pair, "C:/repos/alpha", win_home, wsl=False),
                "unknown",
            )

    def test_r2_p1_4_data_roots_checked_before_realpath_and_child_lstat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            repo = home / "repos" / "app"
            repo.mkdir(parents=True)

            # 1) .codex reparse link must be rejected via lstat BEFORE os.path.realpath
            codex_dir = home / ".codex"
            codex_dir.mkdir(parents=True)
            orig_lstat = os.lstat
            orig_realpath = os.path.realpath

            def _fake_reparse_for(target_paths: set[str]):
                def _lstat(p):
                    st = orig_lstat(p)
                    if str(p) in target_paths:
                        return SimpleNamespace(
                            st_mode=stat.S_IFLNK | 0o777,
                            st_reparse_tag=0xA000000C,
                            st_size=st.st_size,
                            st_mtime=st.st_mtime,
                            st_uid=getattr(st, "st_uid", 0),
                        )
                    return st

                return _lstat

            seen_realpaths: list[str] = []

            def _spy_realpath(p):
                seen_realpaths.append(str(p))
                if str(p) == str(codex_dir):
                    raise AssertionError("realpath called on reparse .codex before lstat")
                return orig_realpath(p)

            with (
                mock.patch.object(workspace_ctx.os, "lstat", side_effect=_fake_reparse_for({str(codex_dir)})),
                mock.patch.object(_remote_probe.os.path, "realpath", side_effect=_spy_realpath),
            ):
                self.assertIsNone(
                    workspace_codex.resolve_codex_desktop_session_by_title(
                        "My Chat", home=home, wsl=False, env={}
                    )
                )

            # 2) .codex/sessions reparse link must be rejected BEFORE os.path.realpath
            sessions_dir = codex_dir / "sessions"
            sessions_dir.mkdir(parents=True)

            def _spy_realpath_sessions(p):
                if str(p) == str(sessions_dir):
                    raise AssertionError("realpath called on reparse sessions before lstat")
                return orig_realpath(p)

            with (
                mock.patch.object(workspace_ctx.os, "lstat", side_effect=_fake_reparse_for({str(sessions_dir)})),
                mock.patch.object(_remote_probe.os.path, "realpath", side_effect=_spy_realpath_sessions),
            ):
                self.assertIsNone(
                    workspace_codex._resolve_codex_rollout_for_thread(
                        codex_dir, "tid-12345678", wsl=False
                    )
                )

            # 3) Antigravity brain/ and .system_generated/logs reparse links rejected BEFORE realpath / child lstat
            agy_root = home / ".gemini" / "antigravity"
            cid = "cid-reparse-1"
            logs_dir = agy_root / "brain" / cid / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            tp = logs_dir / "transcript.jsonl"
            tp.write_text('{"source":"USER_EXPLICIT","content":"hi"}\n', encoding="utf-8")
            brain_dir = agy_root / "brain"

            def _spy_realpath_brain(p):
                if str(p) == str(brain_dir):
                    raise AssertionError("realpath called on reparse brain before lstat")
                return orig_realpath(p)

            with (
                mock.patch.object(workspace_ctx.os, "lstat", side_effect=_fake_reparse_for({str(brain_dir)})),
                mock.patch.object(_remote_probe.os.path, "realpath", side_effect=_spy_realpath_brain),
            ):
                self.assertIsNone(workspace_agy._resolve_agy_ide_transcript(agy_root, cid, wsl=False))
                self.assertIsNone(
                    workspace_agy.resolve_antigravity_ide_session(str(repo), home=home, wsl=False, env={})
                )

            real_logs_str = os.path.realpath(str(logs_dir))
            real_tp_str = os.path.realpath(str(tp))
            real_tp_full_str = os.path.realpath(str(logs_dir / "transcript_full.jsonl"))

            def _lstat_guard_logs(p):
                sp = str(p)
                if sp in (str(tp), str(logs_dir / "transcript_full.jsonl"), real_tp_str, real_tp_full_str):
                    raise AssertionError(f"probed transcript under reparse logs dir: {sp}")
                st = orig_lstat(p)
                if sp in (str(logs_dir), real_logs_str):
                    return SimpleNamespace(
                        st_mode=stat.S_IFLNK | 0o777,
                        st_reparse_tag=0xA000000C,
                        st_size=st.st_size,
                        st_mtime=st.st_mtime,
                        st_uid=getattr(st, "st_uid", 0),
                    )
                return st

            with (
                mock.patch.object(workspace_ctx.os, "lstat", side_effect=_lstat_guard_logs),
                mock.patch.object(workspace_agy.os, "lstat", side_effect=_lstat_guard_logs),
            ):
                self.assertIsNone(workspace_agy._resolve_agy_ide_transcript(agy_root, cid, wsl=False))
                self.assertIsNone(
                    workspace_agy.resolve_antigravity_ide_session(str(repo), home=home, wsl=False, env={})
                )
                self.assertEqual(
                    workspace_agy.discover_antigravity_ide_prior_sessions(str(repo), home=home, wsl=False, env={}),
                    [],
                )

            # 4) Claude .claude/projects and projects/<enc> reparse links rejected BEFORE realpath / child lstat
            projects_dir = home / ".claude" / "projects"
            enc_name = _remote_probe.encode_claude_project_dir(str(repo), wsl=False)[0]
            enc_dir = projects_dir / enc_name
            enc_dir.mkdir(parents=True)
            cli_sid = "12345678-1234-4123-8123-1234567890ab"
            claude_tp = enc_dir / f"{cli_sid}.jsonl"
            claude_tp.write_text('{"sessionId":"' + cli_sid + '","type":"user","message":{"content":"hi"}}\n', encoding="utf-8")

            def _spy_realpath_projects(p):
                if str(p) == str(projects_dir):
                    raise AssertionError("realpath called on reparse .claude/projects before lstat")
                return orig_realpath(p)

            with (
                mock.patch.object(workspace_ctx.os, "lstat", side_effect=_fake_reparse_for({str(projects_dir)})),
                mock.patch.object(_remote_probe.os.path, "realpath", side_effect=_spy_realpath_projects),
            ):
                self.assertIsNone(
                    workspace_claude._resolve_claude_desktop_code_transcript(home, cli_sid, [str(repo)], wsl=False)
                )

            real_enc_str = os.path.realpath(str(enc_dir))
            real_claude_tp_str = os.path.realpath(str(claude_tp))

            def _lstat_guard_enc(p):
                sp = str(p)
                if sp in (str(claude_tp), real_claude_tp_str):
                    raise AssertionError(f"probed transcript under reparse encoded project dir: {sp}")
                st = orig_lstat(p)
                if sp in (str(enc_dir), real_enc_str):
                    return SimpleNamespace(
                        st_mode=stat.S_IFLNK | 0o777,
                        st_reparse_tag=0xA000000C,
                        st_size=st.st_size,
                        st_mtime=st.st_mtime,
                        st_uid=getattr(st, "st_uid", 0),
                    )
                return st

            with mock.patch.object(workspace_claude.os, "lstat", side_effect=_lstat_guard_enc):
                self.assertIsNone(
                    workspace_claude._resolve_claude_desktop_code_transcript(home, cli_sid, [str(repo)], wsl=False)
                )

    def test_r2_p2_mixed_slash_unc_ide_titles_and_cowork_display_case_folding(self) -> None:
        # P2-1: JetBrains & Sublime mixed-slash UNC (\/server\share\...) must NOT fall back to local same-named dir
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            local_tests = home / "repos" / "tests"
            (local_tests / ".git").mkdir(parents=True)

            jb_win = ForegroundWindow(70, "pycharm64.exe", r"tests – [\/server\share\tests] – app.py")
            sub_win = ForegroundWindow(71, "sublime_text.exe", r"\/server\share\tests\app.py (tests) - Sublime Text")
            self.assertEqual(
                parse_ide_window_title(jb_win),
                IdeTitleInfo(root_name="tests", explicit_path=r"\/server\share\tests"),
            )
            self.assertEqual(
                parse_ide_window_title(sub_win),
                IdeTitleInfo(root_name="tests", explicit_path=r"\/server\share\tests\app.py"),
            )
            self.assertEqual(
                workspace_ctx.resolve_ide_workspace_cwd(jb_win, home=home, wsl=False),
                "",
            )
            self.assertEqual(
                workspace_ctx.resolve_ide_workspace_cwd(sub_win, home=home, wsl=False),
                "",
            )

        # P2-2: Cowork display basename matching & conflict detection folds case for Windows drive paths
        win_home = Path("C:/Users/Alice")

        def _fake_validate_local(raw: str, *, home: Path, wsl: bool, env=None) -> str:
            norm = _remote_probe._normalize_cwd(raw, wsl=wsl)
            return norm if _remote_probe._is_win_drive_abs_path(norm) or norm.startswith("/repos/") else ""

        with mock.patch.object(workspace_claude, "_validate_codex_local_cwd", side_effect=_fake_validate_local):
            # Conflict between explicit path C:\repos\app -> local and display: app -> remote for C:\Repos\App
            valid, _unres, _non_local, malformed = workspace_claude._extract_cowork_folders_detailed(
                [r"C:\Repos\App"],
                [{"path": r"C:\repos\app", "kind": "local"}, {"display": "app", "kind": "remote"}],
                home=win_home,
                wsl=False,
            )
            self.assertTrue(malformed)
            self.assertEqual(valid, ())

            # Display-only match with differing case on Windows drive path succeeds
            valid_ok, _unres, _non_local, malformed_ok = workspace_claude._extract_cowork_folders_detailed(
                [r"C:\Repos\App"],
                [{"display": "app", "kind": "local"}],
                home=win_home,
                wsl=False,
            )
            self.assertFalse(malformed_ok)
            self.assertEqual(valid_ok, ("C:/Repos/App",))

            # Conflicting display entries differing only by case for Windows drive path -> malformed
            valid_c, _unres, _non_local, malformed_c = workspace_claude._extract_cowork_folders_detailed(
                [r"C:\Repos\App"],
                [{"display": "App", "kind": "local"}, {"display": "app", "kind": "remote"}],
                home=win_home,
                wsl=False,
            )
            self.assertTrue(malformed_c)
            self.assertEqual(valid_c, ())

            # Two distinct Windows folders colliding on folded basename -> display match rejected as ambiguous
            valid_dup, _unres, _non_local, malformed_dup = workspace_claude._extract_cowork_folders_detailed(
                [r"C:\Repos\App", r"D:\Other\app"],
                [{"display": "app", "kind": "local"}],
                home=win_home,
                wsl=False,
            )
            self.assertTrue(malformed_dup)
            self.assertEqual(valid_dup, ())

            # POSIX paths still preserve case sensitivity for display basenames
            valid_px, _unres, non_local_px, malformed_px = workspace_claude._extract_cowork_folders_detailed(
                ["/repos/App", "/repos/app"],
                [{"display": "App", "kind": "local"}, {"display": "app", "kind": "remote"}],
                home=Path("/home/alice"),
                wsl=False,
            )
            self.assertFalse(malformed_px)
            self.assertEqual(valid_px, ("/repos/App",))
            self.assertEqual(non_local_px, ("/repos/app",))

    def test_r3_p1_1_agy_active_workspaces_blank_lines_and_section_bounds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-r3-p1-1-") as tmp:
            base = Path(tmp)
            home = base / "home"
            repo = home / "repos" / "app"
            repo.mkdir(parents=True)

            mixed_contents = (
                (False, f"Active Workspaces:\n- {repo}\n\n- \\\\server\\share\\repo\n"),
                (False, f"Active Workspaces:\n\n- {repo}\n   \t  \n- \\/server\\share\\repo\n"),
                (True, f"Active Workspaces:\n- {repo}\n\n- /mnt/d/repo\n"),
                (True, f"Active Workspaces:\n- {repo}\n   \n- /mnt/d/repo\n"),
            )
            for idx, (use_wsl, sys_content) in enumerate(mixed_contents):
                cid = f"cid-r3-blank-{idx}"
                cid_dir = home / ".gemini" / "antigravity" / "brain" / cid
                logs_dir = cid_dir / ".system_generated" / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                tp = logs_dir / "transcript.jsonl"
                tp.write_text(
                    json.dumps({"source": "SYSTEM", "type": "SYSTEM_INFO", "content": sys_content}) + "\n",
                    encoding="utf-8",
                )
                ev = workspace_agy._load_agy_ide_evidence(cid_dir, tp, tp.stat(), home, wsl=use_wsl, env={})
                self.assertIn(workspace_agy._AGY_REMOTE_URI_SENTINEL, ev.sys_cwds, msg=f"case {idx}: {ev.sys_cwds}")
                self.assertFalse(
                    workspace_agy._agy_ide_evidence_matches_exact_workspace(ev, str(repo), home, wsl=use_wsl),
                    msg=f"case {idx}: {ev.sys_cwds}",
                )

            # Positive control: section break after blank line stops scanning before unrelated bullets below
            for idx, sep_line in enumerate(("Other Section:", "---", "</user_information>")):
                cid = f"cid-r3-stop-{idx}"
                cid_dir = home / ".gemini" / "antigravity" / "brain" / cid
                logs_dir = cid_dir / ".system_generated" / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                tp = logs_dir / "transcript.jsonl"
                tp.write_text(
                    json.dumps(
                        {
                            "source": "SYSTEM",
                            "type": "SYSTEM_INFO",
                            "content": f"Active Workspaces:\n- {repo}\n\n{sep_line}\n- \\\\server\\share\\unrelated\n",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                ev = workspace_agy._load_agy_ide_evidence(cid_dir, tp, tp.stat(), home, wsl=False, env={})
                self.assertNotIn(workspace_agy._AGY_REMOTE_URI_SENTINEL, ev.sys_cwds, msg=sep_line)
                self.assertTrue(
                    workspace_agy._agy_ide_evidence_matches_exact_workspace(ev, str(repo), home, wsl=False),
                    msg=f"sep={sep_line} sys_cwds={ev.sys_cwds}",
                )

    def test_r3_p1_2_agy_metadata_no_loose_fallback_and_parallel_unc_split(self) -> None:
        win_home = Path("C:/Users/Alice")

        # Structured field rejected for ambiguity/prose MUST drop the line, never truncate via loose inline regex
        for rejected_line in (
            r"Active Document: C:\repos\alpha and beta.py",
            r"Key: C:\repos\alpha and beta.py",
            r"See C:\repos\alpha and beta.py",
            r"Active Document: C:\repos\alpha\foo.py and \\server\share\other\thing.py",
            r"Active Document: C:\repos\alpha\foo.py, /other/repo/bar.py",
        ):
            with self.subTest(rejected_line=rejected_line):
                extracted = workspace_agy._extract_paths_from_metadata_block(
                    rejected_line, win_home, wsl=False
                )
                self.assertEqual(extracted, [])

        # Parallel local + UNC / remote URI splits cleanly and retains conflict sentinel
        parallel_cases = (
            (
                r"Active Document: C:\repos\alpha\foo.py, \\server\share\other\thing.py",
                ["C:/repos/alpha/foo.py", workspace_agy._AGY_REMOTE_URI_SENTINEL],
            ),
            (
                r"Active Document: C:\repos\alpha\foo.py; \/server\share\other\thing.py",
                ["C:/repos/alpha/foo.py", workspace_agy._AGY_REMOTE_URI_SENTINEL],
            ),
            (
                r"Active Document: \\server\share\other\thing.py, C:\repos\alpha\foo.py",
                [workspace_agy._AGY_REMOTE_URI_SENTINEL, "C:/repos/alpha/foo.py"],
            ),
            (
                r"Active Document: C:\repos\alpha\foo.py, file://server/share/other/thing.py",
                [workspace_agy._AGY_REMOTE_URI_SENTINEL, "C:/repos/alpha/foo.py"],
            ),
        )
        with mock.patch.object(
            workspace_agy,
            "_canonical_evidence_path",
            side_effect=lambda p, *, wsl: "" if p == workspace_agy._AGY_REMOTE_URI_SENTINEL else p,
        ):
            for raw_meta, expected in parallel_cases:
                with self.subTest(raw_meta=raw_meta):
                    extracted = workspace_agy._extract_paths_from_metadata_block(
                        raw_meta, win_home, wsl=False
                    )
                    self.assertEqual(extracted, expected)
                    ev = workspace_agy._AgyIdeEvidence(
                        ws_uris=(), sys_cwds=(), l2_paths=tuple(extracted), l3_paths=()
                    )
                    self.assertEqual(
                        workspace_agy._classify_agy_evidence_for_workspace(
                            ev, "C:/repos/alpha", win_home, wsl=False
                        ),
                        "unknown",
                    )

            # Positive control: clean single local document still matches
            clean_ext = workspace_agy._extract_paths_from_metadata_block(
                r"Active Document: C:\repos\alpha\foo.py", win_home, wsl=False
            )
            self.assertEqual(clean_ext, ["C:/repos/alpha/foo.py"])
            ev_ok = workspace_agy._AgyIdeEvidence(
                ws_uris=(), sys_cwds=(), l2_paths=tuple(clean_ext), l3_paths=()
            )
            self.assertEqual(
                workspace_agy._classify_agy_evidence_for_workspace(
                    ev_ok, "C:/repos/alpha", win_home, wsl=False
                ),
                "match",
            )

    def test_r3_p1_3_stepwise_safe_data_dir_zero_child_touch_across_agy_codex_claude(self) -> None:
        orig_lstat = os.lstat
        orig_realpath = os.path.realpath

        def _make_reparse_stat(st: os.stat_result) -> SimpleNamespace:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK | 0o777,
                st_reparse_tag=0xA000000C,
                st_size=st.st_size,
                st_mtime=st.st_mtime,
                st_uid=getattr(st, "st_uid", 0),
            )

        with tempfile.TemporaryDirectory(prefix="avi-r3-p1-3-") as tmp:
            base = Path(tmp)
            home = base / "home"
            repo = home / "repos" / "app"
            repo.mkdir(parents=True)

            # 1) Antigravity: reparse .gemini MUST be rejected before touching .gemini/antigravity or below
            gemini_dir = home / ".gemini"
            agy_root = gemini_dir / "antigravity"
            cid = "cid-r3-gemini-reparse"
            logs_dir = agy_root / "brain" / cid / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            (logs_dir / "transcript.jsonl").write_text(
                json.dumps({"source": "SYSTEM", "content": f"Active Workspaces:\n- {repo}\n"}) + "\n",
                encoding="utf-8",
            )
            ann_dir = agy_root / "annotations"
            ann_dir.mkdir(parents=True)
            (ann_dir / f"{cid}.pbtxt").write_text("ts: 1\n", encoding="utf-8")
            agy_db = agy_root / "conversation_summaries.db"
            agy_writer = _create_wal_sqlite(
                agy_db,
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT, title TEXT, workspace_uris TEXT,
                    source TEXT, parent_conversation_id TEXT, nesting_depth INT,
                    agent_name TEXT, last_modified_time TEXT
                );
                """,
                f"""
                INSERT INTO conversation_summaries VALUES (
                    '{cid}', 'Reparse Gemini Chat', '{json.dumps([repo.as_uri()])}',
                    'CORTEX_TRAJECTORY_SOURCE_IDE', '', 0, 'antigravity', '2026-12-18T10:00:00Z'
                );
                """,
            )
            try:
                gemini_keys = {str(gemini_dir), orig_realpath(str(gemini_dir))}
                gemini_prefixes = tuple(k.rstrip(os.sep) + os.sep for k in gemini_keys)

                def _guard_gemini_lstat(p):
                    sp = os.fspath(p)
                    if sp.startswith(gemini_prefixes):
                        raise AssertionError(f"touched descendant under reparse .gemini: {sp}")
                    st = orig_lstat(p)
                    if sp in gemini_keys:
                        return _make_reparse_stat(st)
                    return st

                def _guard_gemini_realpath(p):
                    sp = os.fspath(p)
                    if sp in gemini_keys or sp.startswith(gemini_prefixes):
                        raise AssertionError(f"realpath called on reparse .gemini subtree: {sp}")
                    return orig_realpath(p)

                with (
                    mock.patch.object(os, "lstat", side_effect=_guard_gemini_lstat),
                    mock.patch.object(os.path, "realpath", side_effect=_guard_gemini_realpath),
                ):
                    self.assertIsNone(
                        workspace_agy.resolve_antigravity_ide_session_by_title(
                            "Reparse Gemini Chat", home=home, wsl=False, env={}
                        )
                    )
                    self.assertIsNone(
                        workspace_agy.resolve_antigravity_ide_session(
                            str(repo), home=home, wsl=False, env={}
                        )
                    )
                    self.assertEqual(
                        workspace_agy.discover_antigravity_ide_prior_sessions(
                            str(repo), home=home, wsl=False, env={}
                        ),
                        [],
                    )
                    self.assertIsNone(workspace_agy._resolve_agy_ide_transcript(agy_root, cid, wsl=False))
                    self.assertEqual(workspace_agy._stat_agy_annotation_mtime(agy_root, cid, wsl=False), 0.0)
            finally:
                agy_writer.close()

            # 2) Codex: reparse sessions/2025 MUST be rejected before lstat/realpath on 2025/12 or 2025/12/18
            codex_dir = home / ".codex"
            sessions_dir = codex_dir / "sessions"
            year_dir = sessions_dir / "2025"
            day_dir = year_dir / "12" / "18"
            day_dir.mkdir(parents=True)
            tid = "550e8400-e29b-41d4-a716-446655440999"
            rollout_file = day_dir / f"rollout-{tid}.jsonl"
            rollout_file.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": str(repo)}}) + "\n",
                encoding="utf-8",
            )
            year_keys = {str(year_dir), orig_realpath(str(year_dir))}
            year_prefixes = tuple(k.rstrip(os.sep) + os.sep for k in year_keys)

            def _guard_codex_year_lstat(p):
                sp = os.fspath(p)
                if sp.startswith(year_prefixes):
                    raise AssertionError(f"touched descendant under reparse sessions/2025: {sp}")
                st = orig_lstat(p)
                if sp in year_keys:
                    return _make_reparse_stat(st)
                return st

            def _guard_codex_year_realpath(p):
                sp = os.fspath(p)
                if sp in year_keys or sp.startswith(year_prefixes):
                    raise AssertionError(f"realpath called on reparse sessions/2025 subtree: {sp}")
                return orig_realpath(p)

            with (
                mock.patch.object(os, "lstat", side_effect=_guard_codex_year_lstat),
                mock.patch.object(os.path, "realpath", side_effect=_guard_codex_year_realpath),
            ):
                self.assertEqual(
                    workspace_codex._validate_codex_rollout_path(
                        str(rollout_file), sessions_dir, tid, wsl=False
                    ),
                    ("rejected", None),
                )
                self.assertIsNone(
                    workspace_codex._resolve_codex_rollout_for_thread(
                        codex_dir, tid, explicit_rollout_path=str(rollout_file), wsl=False
                    )
                )
                self.assertEqual(
                    workspace_codex._validate_codex_rollout_path(
                        str(sessions_dir / "2025" / ".." / "2025" / "12" / "18" / f"rollout-{tid}.jsonl"),
                        sessions_dir,
                        tid,
                        wsl=False,
                    ),
                    ("rejected", None),
                )

            # Positive fallback: missing intermediate subdir returns "missing" and falls back to sessions scan
            fallback_dir = sessions_dir / "2026" / "02" / "03"
            fallback_dir.mkdir(parents=True)
            tid_fb = "550e8400-e29b-41d4-a716-446655440888"
            fb_file = fallback_dir / f"rollout-{tid_fb}.jsonl"
            fb_file.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": tid_fb, "cwd": str(repo)}}) + "\n",
                encoding="utf-8",
            )
            missing_explicit = str(sessions_dir / "2026" / "01" / "02" / f"rollout-{tid_fb}.jsonl")
            self.assertEqual(
                workspace_codex._validate_codex_rollout_path(
                    missing_explicit, sessions_dir, tid_fb, wsl=False
                ),
                ("missing", None),
            )
            fb_hit = workspace_codex._resolve_codex_rollout_for_thread(
                codex_dir, tid_fb, explicit_rollout_path=missing_explicit, wsl=False
            )
            self.assertIsNotNone(fb_hit)
            assert fb_hit is not None
            self.assertEqual(fb_hit[0], Path(orig_realpath(str(fb_file))))

            # 3) Claude Cowork: reparse Claude-3p MUST never enter realpath during sandbox check of another account
            app_support = home / "Library" / "Application Support"
            claude_ok = app_support / "Claude"
            claude_3p = app_support / "Claude-3p"
            local_sid = "local_550e8400-e29b-41d4-a716-446655440777"
            cli_sid = "660e8400-e29b-41d4-a716-446655440777"
            acct_dir = claude_ok / "local-agent-mode-sessions" / "org-1" / "acct-1"
            acct_dir.mkdir(parents=True)
            (claude_3p / "local-agent-mode-sessions").mkdir(parents=True)

            sess_dir = acct_dir / local_sid[len("local_") : len("local_") + 8]
            sess_dir.mkdir(parents=True)
            (sess_dir / "audit.jsonl").write_text(
                json.dumps(
                    {
                        "sessionId": cli_sid,
                        "type": "user",
                        "message": {"role": "user", "content": "Hello Cowork"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            meta_file = acct_dir / f"{local_sid}.json"
            meta_file.write_text(
                json.dumps(
                    {
                        "sessionId": local_sid,
                        "cliSessionId": cli_sid,
                        "title": "Cowork Sandbox Guard",
                        "userSelectedFolders": [str(repo)],
                        "resolvedFolderKinds": {str(repo): "local"},
                        "lastActivityAt": "2026-12-18T10:00:00Z",
                    }
                ),
                encoding="utf-8",
            )

            c3p_keys = {str(claude_3p), orig_realpath(str(claude_3p))}
            c3p_prefixes = tuple(k.rstrip(os.sep) + os.sep for k in c3p_keys)

            def _guard_c3p_lstat(p):
                sp = os.fspath(p)
                if sp.startswith(c3p_prefixes):
                    raise AssertionError(f"touched descendant under reparse Claude-3p: {sp}")
                st = orig_lstat(p)
                if sp in c3p_keys:
                    return _make_reparse_stat(st)
                return st

            def _guard_c3p_realpath(p):
                sp = os.fspath(p)
                if sp in c3p_keys or sp.startswith(c3p_prefixes):
                    raise AssertionError(f"realpath called on reparse Claude-3p subtree: {sp}")
                return orig_realpath(p)

            with (
                mock.patch.object(
                    workspace_claude, "_iter_claude_desktop_roots", return_value=(claude_ok, claude_3p)
                ),
                mock.patch.object(os, "lstat", side_effect=_guard_c3p_lstat),
                mock.patch.object(os.path, "realpath", side_effect=_guard_c3p_realpath),
            ):
                m_cowork = workspace_claude.resolve_claude_desktop_session_by_title(
                    "Cowork Sandbox Guard - Claude",
                    page_url=f"app://localhost/cowork/{local_sid}",
                    home=home,
                    wsl=False,
                    env={},
                )
                self.assertIsNotNone(m_cowork)
                assert m_cowork is not None
                self.assertEqual(m_cowork.matched_by, "claude_desktop_cowork")
                self.assertEqual(m_cowork.cwd, _remote_probe._safe_realpath(str(repo), wsl=False))
                self.assertTrue(m_cowork.cold_start_prior_eligible)

                # Positive sandbox guard: folder inside valid Claude/local-agent-mode-sessions is still stripped
                sandbox_folder = claude_ok / "local-agent-mode-sessions" / "sandbox-ws"
                sandbox_folder.mkdir(parents=True)
                meta_file.write_text(
                    json.dumps(
                        {
                            "sessionId": local_sid,
                            "cliSessionId": cli_sid,
                            "title": "Cowork Sandbox Guard",
                            "userSelectedFolders": [str(sandbox_folder)],
                            "resolvedFolderKinds": {str(sandbox_folder): "local"},
                            "lastActivityAt": "2026-12-18T10:05:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
                m_sandbox = workspace_claude.resolve_claude_desktop_session_by_title(
                    "Cowork Sandbox Guard - Claude",
                    page_url=f"app://localhost/cowork/{local_sid}",
                    home=home,
                    wsl=False,
                    env={},
                )
                self.assertIsNotNone(m_sandbox)
                assert m_sandbox is not None
                self.assertEqual(m_sandbox.cwd, "")
                self.assertFalse(m_sandbox.cold_start_prior_eligible)

    def test_r4_p1_agy_quoted_unc_l2_no_l3_fallback_dir_and_codex_alias_guard(self) -> None:
        win_home = Path("C:/Users/Alice")

        # 1) Quoted local + UNC (all four slash combos) retains remote conflict sentinel
        quoted_cases = (
            r'Active Document: "C:\repos\alpha\foo.py", "\\server\share\other\thing.py"',
            r'Active Document: "C:\repos\alpha\foo.py", "//server/share/other/thing.py"',
            r"Active Document: 'C:\repos\alpha\foo.py', '/\server\share\other\thing.py'",
            r"Active Document: `C:\repos\alpha\foo.py`, `\/server/share/other/thing.py`",
            r'Active Document: "C:\repos\alpha\foo.py", \\server\share\other\thing.py',
        )
        with mock.patch.object(
            workspace_agy,
            "_canonical_evidence_path",
            side_effect=lambda p, *, wsl: "" if p == workspace_agy._AGY_REMOTE_URI_SENTINEL else p,
        ):
            for raw_meta in quoted_cases:
                with self.subTest(raw_meta=raw_meta):
                    extracted = workspace_agy._extract_paths_from_metadata_block(
                        raw_meta, win_home, wsl=False
                    )
                    self.assertEqual(
                        extracted,
                        ["C:/repos/alpha/foo.py", workspace_agy._AGY_REMOTE_URI_SENTINEL],
                    )
                    # 2) L2 mixed local + remote sentinel MUST stay "unknown" even with prior L3 tool calls
                    ev_l2_l3 = workspace_agy._AgyIdeEvidence(
                        ws_uris=(),
                        sys_cwds=(),
                        l2_paths=tuple(extracted),
                        l3_paths=("C:/repos/alpha/a.py", "C:/repos/alpha/b.py"),
                    )
                    self.assertEqual(
                        workspace_agy._classify_agy_evidence_for_workspace(
                            ev_l2_l3, "C:/repos/alpha", win_home, wsl=False
                        ),
                        "unknown",
                    )

            # Even 2 local L2 paths + 1 remote sentinel + L3 tool calls fails closed to "unknown"
            ev_multi_remote = workspace_agy._AgyIdeEvidence(
                ws_uris=(),
                sys_cwds=(),
                l2_paths=(
                    "C:/repos/alpha/a.py",
                    "C:/repos/alpha/b.py",
                    workspace_agy._AGY_REMOTE_URI_SENTINEL,
                ),
                l3_paths=("C:/repos/alpha/a.py", "C:/repos/alpha/b.py"),
            )
            self.assertEqual(
                workspace_agy._classify_agy_evidence_for_workspace(
                    ev_multi_remote, "C:/repos/alpha", win_home, wsl=False
                ),
                "unknown",
            )

            # 3) Directory name containing "and"/"or" (e.g. Research and Development) is preserved
            rd_path = r"Active Document: C:\repos\Research and Development\main.py"
            self.assertEqual(
                workspace_agy._extract_paths_from_metadata_block(rd_path, win_home, wsl=False),
                ["C:/repos/Research and Development/main.py"],
            )
            rd_dir_slash = r"Active Document: C:\repos\Research and Development" + "\\"
            self.assertEqual(
                workspace_agy._extract_paths_from_metadata_block(rd_dir_slash, win_home, wsl=False),
                ["C:/repos/Research and Development"],
            )

        # End-to-end JSONL check: latest Research and Development overrides older alpha;
        # latest ambiguous field stops scanning older alpha and does not fall back to L3
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            brain = home / ".gemini" / "antigravity" / "brain"
            alpha_ws = root / "repos" / "alpha"
            alpha_ws.mkdir(parents=True)

            def _write_transcript(cid: str, records: list[dict[str, object]]) -> tuple[Path, Path]:
                cdir = brain / cid
                logs = cdir / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                tp = logs / "transcript.jsonl"
                tp.write_text(
                    "\n".join(json.dumps(r) for r in records) + "\n",
                    encoding="utf-8",
                )
                return cdir, tp

            with mock.patch.object(
                workspace_agy,
                "_canonical_evidence_path",
                side_effect=lambda p, *, wsl: "" if p == workspace_agy._AGY_REMOTE_URI_SENTINEL else p,
            ):
                # 3a) Latest turn is Research and Development\main.py; earlier turn was alpha\foo.py
                cdir_rd, tp_rd = _write_transcript(
                    "r4-rd-dir",
                    [
                        {
                            "source": "USER_EXPLICIT",
                            "content": "<ADDITIONAL_METADATA>\nActive Document: C:\\repos\\alpha\\foo.py\n</ADDITIONAL_METADATA>",
                        },
                        {
                            "source": "USER_EXPLICIT",
                            "content": "<ADDITIONAL_METADATA>\nActive Document: C:\\repos\\Research and Development\\main.py\n</ADDITIONAL_METADATA>",
                        },
                    ],
                )
                ev_rd = workspace_agy._load_agy_ide_evidence(cdir_rd, tp_rd, tp_rd.stat(), win_home, wsl=False)
                self.assertEqual(
                    workspace_agy._classify_agy_evidence_for_workspace(ev_rd, "C:/repos/alpha", win_home, wsl=False),
                    "other",
                )
                self.assertEqual(
                    workspace_agy._classify_agy_evidence_for_workspace(
                        ev_rd, "C:/repos/Research and Development", win_home, wsl=False
                    ),
                    "match",
                )

                # 3b) Latest turn has ambiguous rejected field; MUST NOT adopt older alpha turn or L3 tool calls
                cdir_amb, tp_amb = _write_transcript(
                    "r4-amb-stop",
                    [
                        {
                            "source": "USER_EXPLICIT",
                            "content": "<ADDITIONAL_METADATA>\nActive Document: C:\\repos\\alpha\\foo.py\n</ADDITIONAL_METADATA>",
                        },
                        {
                            "source": "MODEL",
                            "tool_calls": [
                                {"name": "read_file", "args": {"Path": r"C:\repos\alpha\a.py"}},
                                {"name": "read_file", "args": {"Path": r"C:\repos\alpha\b.py"}},
                            ],
                        },
                        {
                            "source": "USER_EXPLICIT",
                            "content": "<ADDITIONAL_METADATA>\nActive Document: C:\\repos\\alpha and beta.py\n</ADDITIONAL_METADATA>",
                        },
                    ],
                )
                ev_amb = workspace_agy._load_agy_ide_evidence(cdir_amb, tp_amb, tp_amb.stat(), win_home, wsl=False)
                self.assertTrue(ev_amb.l2_ambiguous)
                self.assertEqual(
                    workspace_agy._classify_agy_evidence_for_workspace(ev_amb, "C:/repos/alpha", win_home, wsl=False),
                    "unknown",
                )

                # 3c) Latest turn has quoted local + UNC alongside two prior L3 alpha tool calls -> fails closed "unknown"
                cdir_mix, tp_mix = _write_transcript(
                    "r4-mix-unc",
                    [
                        {
                            "source": "MODEL",
                            "tool_calls": [
                                {"name": "read_file", "args": {"Path": r"C:\repos\alpha\a.py"}},
                                {"name": "read_file", "args": {"Path": r"C:\repos\alpha\b.py"}},
                            ],
                        },
                        {
                            "source": "USER_EXPLICIT",
                            "content": (
                                '<ADDITIONAL_METADATA>\nActive Document: "C:\\repos\\alpha\\foo.py", '
                                r'"\\server\share\other\thing.py"'
                                "\n</ADDITIONAL_METADATA>"
                            ),
                        },
                    ],
                )
                ev_mix = workspace_agy._load_agy_ide_evidence(cdir_mix, tp_mix, tp_mix.stat(), win_home, wsl=False)
                self.assertEqual(
                    workspace_agy._classify_agy_evidence_for_workspace(ev_mix, "C:/repos/alpha", win_home, wsl=False),
                    "unknown",
                )

            # 4) Codex fallback alias guard: non-alias OldUser/.codex reparse link MUST NEVER touch .codex/sessions
            orig_lstat = os.lstat
            orig_realpath = os.path.realpath
            codex_cur = home / ".codex"
            sessions_cur = codex_cur / "sessions"
            sessions_cur.mkdir(parents=True)

            old_home = root / "OldUser"
            old_codex = old_home / ".codex"
            old_sessions = old_codex / "sessions"
            old_day = old_sessions / "2025" / "12" / "18"
            old_day.mkdir(parents=True)
            tid = "550e8400-e29b-41d4-a716-446655440998"
            old_rollout = old_day / f"rollout-{tid}.jsonl"
            old_rollout.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": str(alpha_ws)}}) + "\n",
                encoding="utf-8",
            )

            old_codex_keys = {str(old_codex), orig_realpath(str(old_codex))}
            old_codex_prefixes = tuple(k.rstrip(os.sep) + os.sep for k in old_codex_keys)

            def _guard_old_codex_lstat(p):
                sp = os.fspath(p)
                norm_sp = sp.replace("/", os.sep)
                if norm_sp.startswith(old_codex_prefixes):
                    raise AssertionError(f"touched descendant under untrusted OldUser/.codex: {sp}")
                st = orig_lstat(p)
                if norm_sp in old_codex_keys:
                    return SimpleNamespace(
                        st_mode=stat.S_IFLNK | 0o777,
                        st_uid=st.st_uid,
                        st_size=st.st_size,
                        st_mtime=st.st_mtime,
                        st_dev=st.st_dev,
                        st_ino=st.st_ino,
                        st_file_attributes=0x0400,
                    )
                return st

            def _guard_old_codex_realpath(p):
                sp = os.fspath(p)
                norm_sp = sp.replace("/", os.sep)
                if norm_sp in old_codex_keys or norm_sp.startswith(old_codex_prefixes):
                    raise AssertionError(f"realpath called on untrusted OldUser/.codex: {sp}")
                return orig_realpath(p)

            with (
                mock.patch.object(os, "lstat", side_effect=_guard_old_codex_lstat),
                mock.patch.object(os.path, "realpath", side_effect=_guard_old_codex_realpath),
            ):
                self.assertEqual(
                    workspace_codex._validate_codex_rollout_path(
                        str(old_rollout), sessions_cur, tid, wsl=False
                    ),
                    ("rejected", None),
                )
                self.assertIsNone(
                    workspace_codex._resolve_codex_rollout_for_thread(
                        codex_cur, tid, explicit_rollout_path=str(old_rollout), wsl=False
                    )
                )


class TestWindowsAppScopeClassification(unittest.TestCase):
    """Native Windows foreground process classification, .exe case folding, and anti-cross-talk bounds."""

    def test_windows_process_categories_and_admin_titles(self) -> None:
        is_term = lambda w: is_windows_terminal_process(w.process) or is_terminal_window(w)

        for proc in ("WindowsTerminal.exe", "WINDOWSTERMINAL.EXE", "OpenConsole.exe", "conhost.exe"):
            win = ForegroundWindow(10, proc, "pwsh")
            self.assertEqual(classify_window_category(win, is_terminal=is_term), "terminal", msg=proc)
            self.assertFalse(is_claude_desktop_window(ForegroundWindow(10, proc, "Fix - Claude Code")))
            self.assertFalse(is_codex_desktop_window(ForegroundWindow(10, proc, "Fix - Codex")))

        for proc in ("Code.exe", "CODE.EXE", "Cursor.exe", "Antigravity.EXE", "pycharm64.exe"):
            win = ForegroundWindow(20, proc, "app.py - repo - Code")
            self.assertEqual(classify_window_category(win, is_terminal=is_term), "coding_gui", msg=proc)
        self.assertTrue(is_antigravity_ide_window(ForegroundWindow(21, "Antigravity.EXE", "Chat")))

        # Codex / ChatGPT Desktop windows (including Administrator suffix)
        self.assertTrue(is_codex_desktop_window(ForegroundWindow(30, "ChatGPT.EXE", "New Chat")))
        self.assertTrue(is_codex_desktop_window(ForegroundWindow(31, "Codex.exe", "Fix bug - Codex")))
        self.assertTrue(is_codex_desktop_window(ForegroundWindow(32, "CODEX.EXE", "Fix bug - Codex [Administrator]")))
        self.assertFalse(is_codex_desktop_window(ForegroundWindow(33, "codex.exe", "✳ codex")))
        self.assertFalse(is_codex_desktop_window(ForegroundWindow(34, "codex.exe", "codex [#abcd1234] - Codex")))

        # Claude Desktop windows (including Administrator / (Admin) suffix)
        self.assertTrue(is_claude_desktop_window(ForegroundWindow(40, "Claude.exe", "Refactor - Claude Code")))
        self.assertTrue(
            is_claude_desktop_window(ForegroundWindow(41, "CLAUDE.EXE", "Refactor - Claude Code [Administrator]"))
        )
        self.assertTrue(is_claude_desktop_window(ForegroundWindow(42, "Claude.exe", "Notes - Claude (Admin)")))
        self.assertFalse(is_claude_desktop_window(ForegroundWindow(43, "claude.exe", r"C:\Users\me\.local\bin\claude.exe")))
        self.assertFalse(is_claude_desktop_window(ForegroundWindow(44, "claude.exe", "claude [#abcd1234] - Claude")))

        # IDE title parser accepts Windows ~\ and drive explicit paths
        self.assertEqual(
            parse_ide_window_title(ForegroundWindow(50, "pycharm64.exe", r"demo – [~\repos\demo] – app.py")),
            IdeTitleInfo(root_name="demo", explicit_path=r"~\repos\demo"),
        )
        self.assertEqual(
            parse_ide_window_title(ForegroundWindow(51, "sublime_text.exe", r"C:\repos\demo\main.py (demo) - Sublime Text")),
            IdeTitleInfo(root_name="demo", explicit_path=r"C:\repos\demo\main.py"),
        )


class TestM2HealthAuditSeamFixes(unittest.TestCase):
    """Regression tests for M2 health-audit fixes B2 (POSIX symlinks), B3 (AGY multi-root), and B4 (Win AGY CLI)."""

    def test_resolve_safe_data_dir_and_sqlite_allow_posix_symlink_dirs_but_reject_windows_reparse(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2-sym-") as td:
            root = Path(td)
            home = root / "home"
            real_codex = root / "external_store" / "codex_data"
            real_sqlite = real_codex / "sqlite"
            real_sqlite.mkdir(parents=True)
            home.mkdir()
            db_path = real_sqlite / "codex.db"
            writer = _create_wal_sqlite(
                db_path,
                "CREATE TABLE t (k TEXT); INSERT INTO t VALUES ('ok');",
                "INSERT INTO t VALUES ('wal');",
            )
            try:
                # 1) Windows mode (mock is_windows=True): reparse point dir MUST be rejected
                fake_dir = home / ".codex"
                fake_dir.mkdir()
                real_lstat = os.lstat

                def _win_junction_lstat(p: object) -> object:
                    if os.fspath(p) == os.fspath(fake_dir):  # type: ignore[arg-type]
                        return SimpleNamespace(st_mode=(stat.S_IFDIR | 0o755), st_reparse_tag=0xA0000003)
                    return real_lstat(p)  # type: ignore[arg-type]

                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(workspace_ctx.os, "lstat", side_effect=_win_junction_lstat),
                ):
                    st_win: list[str] = []
                    self.assertEqual(
                        workspace_ctx._resolve_safe_data_dir(home, ".codex", wsl=False, status_out=st_win),
                        "",
                    )
                    self.assertEqual(st_win, ["rejected"])

                # 2) POSIX mode (mock is_wsl_or_posix_host=True): legitimate symlinked data dir MUST be followed
                #    via synthetic lstat/stat/realpath (works natively on Windows CI without os.getuid or symlink privileges)
                sym_codex = home / ".codex_sym"
                sym_sqlite = sym_codex / "sqlite"
                sym_db = sym_sqlite / "codex.db"
                real_stat = os.stat
                real_safe_realpath = workspace_ctx._safe_realpath

                def _posix_sym_lstat(p: object) -> object:
                    ps = os.fspath(p)  # type: ignore[arg-type]
                    if ps == os.fspath(sym_codex):
                        return SimpleNamespace(st_mode=(stat.S_IFLNK | 0o777))
                    if ps == os.fspath(sym_sqlite):
                        return SimpleNamespace(st_mode=(stat.S_IFLNK | 0o777))
                    if ps == os.fspath(sym_db):
                        return real_lstat(db_path)
                    if ps in (f"{sym_db}-wal", f"{sym_db}-shm"):
                        return real_lstat(f"{db_path}{ps[len(str(sym_db)):]}")
                    return real_lstat(p)  # type: ignore[arg-type]

                def _posix_sym_stat(p: object) -> object:
                    ps = os.fspath(p)  # type: ignore[arg-type]
                    if ps == os.fspath(sym_codex):
                        return real_lstat(real_codex)
                    if ps == os.fspath(sym_sqlite):
                        return real_lstat(real_sqlite)
                    return real_stat(p)  # type: ignore[arg-type]

                def _posix_sym_realpath(p: str, *, wsl: bool = False) -> str:
                    if p == os.fspath(sym_codex):
                        return os.path.realpath(real_codex)
                    if p == os.fspath(sym_sqlite):
                        return os.path.realpath(real_sqlite)
                    if p == os.fspath(sym_db):
                        return os.path.realpath(db_path)
                    return real_safe_realpath(p, wsl=wsl)

                with (
                    _without_os_getuid(),
                    mock.patch.object(workspace_ctx._os_compat, "is_wsl_or_posix_host", return_value=True),
                    mock.patch.object(workspace_ctx.os, "lstat", side_effect=_posix_sym_lstat),
                    mock.patch.object(workspace_ctx.os, "stat", side_effect=_posix_sym_stat),
                    mock.patch.object(workspace_ctx, "_safe_realpath", side_effect=_posix_sym_realpath),
                    mock.patch.object(
                        workspace_ctx,
                        "_resolve_safe_local_dir",
                        side_effect=lambda p, *, wsl: os.path.realpath(real_codex) if p == os.fspath(sym_codex) else "",
                    ),
                ):
                    st_pos: list[str] = []
                    resolved = workspace_ctx._resolve_safe_data_dir(home, ".codex_sym", wsl=False, status_out=st_pos)
                    self.assertEqual(resolved, os.path.realpath(real_codex))
                    self.assertEqual(st_pos, ["ok"])
                    with workspace_ctx.open_readonly_sqlite(sym_db, wsl=False) as conn:
                        self.assertIsNotNone(conn)
                        assert conn is not None
                        with contextlib.closing(conn.execute("SELECT k FROM t ORDER BY k")) as cur:
                            self.assertEqual([r[0] for r in cur.fetchall()], ["ok", "wal"])

                # 3) Real OS symlink check on POSIX hosts (verifies end-to-end stow-style ~/.codex & ~/.codex/sqlite)
                if os.name != "nt":
                    real_sym = home / ".codex_real_sym"
                    os.symlink(real_codex, real_sym)
                    self.assertEqual(
                        workspace_ctx._resolve_safe_data_dir(home, ".codex_real_sym", wsl=False),
                        os.path.realpath(real_codex),
                    )
                    with workspace_ctx.open_readonly_sqlite(real_sym / "sqlite" / "codex.db", wsl=False) as conn:
                        self.assertIsNotNone(conn)
                    # WSL slow-mount symlink MUST still be rejected on POSIX
                    wsl_sym = home / ".codex_mnt"
                    os.symlink("/mnt/c/Users/dev/.codex", wsl_sym)
                    st_wsl: list[str] = []
                    self.assertEqual(
                        workspace_ctx._resolve_safe_data_dir(home, ".codex_mnt", wsl=True, status_out=st_wsl),
                        "",
                    )
                    self.assertEqual(st_wsl, ["rejected"])
            finally:
                writer.close()

    def test_agy_multi_root_io_error_or_rejected_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2-agy-root-") as td:
            root = Path(td)
            home = root / "home"
            repo_a = root / "repo_a"
            repo_a.mkdir(parents=True)
            root1 = home / ".gemini" / "antigravity"
            root2 = home / ".gemini" / "antigravity-ide"
            root1.mkdir(parents=True)
            root2.mkdir(parents=True)
            cid1 = "aaaaaaaa-1111-2222-3333-444444444444"
            tp1 = root1 / "brain" / cid1 / ".system_generated" / "logs" / "transcript.jsonl"
            tp1.parent.mkdir(parents=True)
            tp1.write_text(json.dumps({"role": "user", "content": "hello"}) + "\n", encoding="utf-8")

            db1 = root1 / "conversation_summaries.db"
            conn1 = sqlite3.connect(str(db1))
            try:
                conn1.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id TEXT, title TEXT, workspace_uris TEXT, last_modified_time TEXT, "
                    "source TEXT, parent_conversation_id TEXT, nesting_depth INT, agent_name TEXT)"
                )
                conn1.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        cid1,
                        "Shared Title",
                        json.dumps([repo_a.as_uri()]),
                        "2026-12-18T10:00:00Z",
                        "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                        "",
                        0,
                        "",
                    ),
                )
                conn1.commit()
            finally:
                conn1.close()

            # Baseline: both roots readable -> binds cleanly to cid1
            veto_ok: list[str] = []
            m_ok = workspace_agy.resolve_antigravity_ide_session_by_title(
                "Shared Title", home=home, wsl=False, env={"HOME": str(home)}, veto_out=veto_ok
            )
            self.assertIsNotNone(m_ok)
            assert m_ok is not None
            self.assertEqual(m_ok.session_id, cid1)
            self.assertEqual(veto_ok, [])

            # Fault injection: root2 raises PermissionError on lstat -> MUST fail closed (veto db_error, no single-root hijack)
            real_lstat = os.lstat

            def _perm_err_root2(p: object) -> object:
                if os.fspath(p) == os.fspath(root2):  # type: ignore[arg-type]
                    raise PermissionError("access denied")
                return real_lstat(p)  # type: ignore[arg-type]

            veto_err: list[str] = []
            with mock.patch.object(workspace_ctx.os, "lstat", side_effect=_perm_err_root2):
                m_err = workspace_agy.resolve_antigravity_ide_session_by_title(
                    "Shared Title", home=home, wsl=False, env={"HOME": str(home)}, veto_out=veto_err
                )
            self.assertIsNone(m_err)
            self.assertEqual(veto_err, ["db_error"])

            # Prior discovery also must NOT report "complete" when a sibling root fails with io_error
            prior_st: list[str] = []
            with mock.patch.object(workspace_ctx.os, "lstat", side_effect=_perm_err_root2):
                workspace_agy.discover_antigravity_ide_prior_sessions(
                    str(repo_a),
                    home=home,
                    wsl=False,
                    env={"HOME": str(home)},
                    status_out=prior_st,
                )
            self.assertEqual(prior_st, ["transient_error"])

            # Fault injection: root2 directory is readable, but root2/conversation_summaries.db raises
            # PermissionError on lstat -> MUST fail closed (db_error / transient_error) and MUST NOT bind
            # root1's same-titled session or fall back to root2's legacy brain/ scan.
            db2 = root2 / "conversation_summaries.db"
            cid2 = "bbbbbbbb-1111-2222-3333-444444444444"
            tp2 = root2 / "brain" / cid2 / ".system_generated" / "logs" / "transcript.jsonl"
            tp2.parent.mkdir(parents=True)
            tp2.write_text(
                json.dumps({"role": "user", "content": f"working in {repo_a}"}) + "\n",
                encoding="utf-8",
            )
            db2_real = os.path.realpath(db2)

            def _perm_err_db2(p: object) -> object:
                ps = os.fspath(p)  # type: ignore[arg-type]
                if ps in (os.fspath(db2), db2_real):
                    raise PermissionError("db access denied")
                return real_lstat(p)  # type: ignore[arg-type]

            veto_db2: list[str] = []
            with mock.patch.object(workspace_agy.os, "lstat", side_effect=_perm_err_db2):
                m_db2 = workspace_agy.resolve_antigravity_ide_session_by_title(
                    "Shared Title", home=home, wsl=False, env={"HOME": str(home)}, veto_out=veto_db2
                )
            self.assertIsNone(m_db2)
            self.assertEqual(veto_db2, ["db_error"])

            prior_db2_st: list[str] = []
            with mock.patch.object(workspace_agy.os, "lstat", side_effect=_perm_err_db2):
                prior_db2_res = workspace_agy.discover_antigravity_ide_prior_sessions(
                    str(repo_a),
                    home=home,
                    wsl=False,
                    env={"HOME": str(home)},
                    status_out=prior_db2_st,
                )
            self.assertEqual(prior_db2_st, ["transient_error"])
            self.assertNotIn(cid2, {str(item.get("session_id") or "") for item in prior_db2_res})

            # Fault injection: root2/brain raises PermissionError when root2 has no DB -> transient_error
            brain2 = root2 / "brain"
            brain2_real = os.path.realpath(brain2)

            def _perm_err_brain2(p: object) -> object:
                ps = os.fspath(p)  # type: ignore[arg-type]
                if ps in (os.fspath(brain2), brain2_real):
                    raise PermissionError("brain access denied")
                return real_lstat(p)  # type: ignore[arg-type]

            prior_b2_st: list[str] = []
            with mock.patch.object(workspace_agy.os, "lstat", side_effect=_perm_err_brain2):
                workspace_agy.discover_antigravity_ide_prior_sessions(
                    str(repo_a),
                    home=home,
                    wsl=False,
                    env={"HOME": str(home)},
                    status_out=prior_b2_st,
                )
            self.assertEqual(prior_b2_st, ["transient_error"])

    def test_db_probe_lstat_permission_error_fails_closed_for_remote_probe_and_codex(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2-db-perm-") as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            repo.mkdir(parents=True)
            cli_dir = home / ".gemini" / "antigravity-cli"
            cli_db = cli_dir / "conversation_summaries.db"
            brain_cid = "cccccccc-1111-2222-3333-444444444444"
            brain_tp = cli_dir / "brain" / brain_cid / ".system_generated" / "logs" / "transcript.jsonl"
            brain_tp.parent.mkdir(parents=True)
            brain_tp.write_text(json.dumps({"role": "user", "content": "hi"}) + "\n", encoding="utf-8")

            codex_dir = home / ".codex"
            codex_dir.mkdir(parents=True)
            state_db = codex_dir / "state_5.sqlite"
            state_db_real = os.path.realpath(state_db)
            real_lstat = os.lstat

            def _perm_err_cli_db(p: object) -> object:
                if os.fspath(p) == os.fspath(cli_db):  # type: ignore[arg-type]
                    raise PermissionError("cli db denied")
                return real_lstat(p)  # type: ignore[arg-type]

            budget = _remote_probe._PriorScanBudget(max_scan_sec=5.0)
            with mock.patch.object(_remote_probe.os, "lstat", side_effect=_perm_err_cli_db):
                cands, vetoes, st = _remote_probe._scan_agy_cli_db_for_prior(
                    str(repo), home, wsl=False, budget=budget
                )
            self.assertEqual((cands, vetoes, st), ([], set(), "transient_error"))
            self.assertTrue(budget.transient_error)

            budget2 = _remote_probe._PriorScanBudget(max_scan_sec=5.0)
            with mock.patch.object(_remote_probe.os, "lstat", side_effect=_perm_err_cli_db):
                disc = _remote_probe._discover_agy_prior_meta(
                    str(repo), home, wsl=False, goal=3, budget=budget2
                )
            self.assertEqual(disc, [])
            self.assertTrue(budget2.transient_error)

            def _perm_err_state_db(p: object) -> object:
                ps = os.fspath(p)  # type: ignore[arg-type]
                if ps in (os.fspath(state_db), state_db_real):
                    raise PermissionError("codex state db denied")
                return real_lstat(p)  # type: ignore[arg-type]

            with mock.patch.object(workspace_codex.os, "lstat", side_effect=_perm_err_state_db):
                status, rp = workspace_codex._lookup_codex_state_rollout(
                    codex_dir, "dddddddd-1111-2222-3333-444444444444", wsl=False
                )
            self.assertEqual((status, rp), ("unverifiable", ""))

    def test_remote_probe_post_close_loops_check_budget_before_first_item(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-m2-probe-budget-") as td:
            root = Path(td).resolve()
            home = root / "home"
            repo = root / "repo"
            repo.mkdir(parents=True)
            cli_dir = home / ".gemini" / "antigravity-cli"
            cli_dir.mkdir(parents=True)
            cli_db = cli_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(cli_db))
            try:
                conn.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                    "nesting_depth INT, source TEXT, agent_name TEXT)"
                )
                for idx in range(5):
                    conn.execute(
                        "INSERT INTO conversation_summaries VALUES (?, ?, '', 0, 'CORTEX_TRAJECTORY_SOURCE_CLI', '')",
                        (f"eeeeeeee-0000-0000-0000-{idx:012d}", json.dumps([repo.as_uri()])),
                    )
                conn.commit()
            finally:
                conn.close()

            budget = _remote_probe._PriorScanBudget(max_scan_sec=5.0)
            orig_open = _remote_probe._open_remote_readonly_sqlite

            @contextlib.contextmanager
            def _expire_on_close(db_path: Path | str, *, wsl: bool, budget: _remote_probe._PriorScanBudget):
                with orig_open(db_path, wsl=wsl, budget=budget) as c:
                    yield c
                # Simulate budget expiring right as SQLite closes
                budget.deadline = 1e-9

            with (
                mock.patch.object(_remote_probe, "_open_remote_readonly_sqlite", side_effect=_expire_on_close),
                mock.patch.object(_remote_probe, "_classify_agy_db_row_veto") as m_classify,
                mock.patch.object(_remote_probe, "_resolve_agy_prior_transcript") as m_resolve,
                mock.patch.object(_remote_probe, "_stat_file_fingerprint") as m_stat,
            ):
                cands, _vetoes, status = _remote_probe._scan_agy_cli_db_for_prior(
                    str(repo), home, wsl=False, budget=budget
                )
            self.assertEqual(status, "scan_incomplete")
            self.assertEqual(cands, [])
            self.assertEqual(m_classify.call_count, 0)
            self.assertEqual(m_resolve.call_count, 0)
            self.assertEqual(m_stat.call_count, 0)

            # Subcase 2: budget expires right after transcript resolution -> fingerprint stat loop exits immediately
            budget2 = _remote_probe._PriorScanBudget(max_scan_sec=5.0)
            fake_tp = str(cli_dir / "brain" / "eeeeeeee-0000-0000-0000-000000000000" / "t.jsonl")

            def _resolve_then_expire(*_args: object, **_kwargs: object) -> str:
                budget2.deadline = 1e-9
                return fake_tp

            with (
                mock.patch.object(
                    _remote_probe, "_resolve_agy_prior_transcript", side_effect=_resolve_then_expire
                ) as m_resolve2,
                mock.patch.object(_remote_probe, "_stat_file_fingerprint") as m_stat2,
            ):
                cands2, _vetoes2, status2 = _remote_probe._scan_agy_cli_db_for_prior(
                    str(repo), home, wsl=False, budget=budget2
                )
            self.assertGreater(m_resolve2.call_count, 0)
            self.assertEqual(status2, "scan_incomplete")
            self.assertEqual(cands2, [])
            self.assertEqual(m_stat2.call_count, 0)

    def test_session_title_get_type_hints_resolves_sequence(self) -> None:
        import typing
        from agent_voice_input import session_title

        hints1 = typing.get_type_hints(session_title._match_cached_windows_ancestor)
        hints2 = typing.get_type_hints(session_title._find_ancestor_cli)
        self.assertIn("chain", hints1)
        self.assertIn("win_chain", hints2)

    def test_remote_probe_agy_prior_transcript_accepts_windows_backslash_paths(self) -> None:
        cid = "bbbbbbbb-1111-2222-3333-444444444444"
        win_home = Path(r"C:\Users\Alice")
        exp_real = f"C:/Users/Alice/.gemini/antigravity-cli/brain/{cid}"
        win_tp_bs = rf"C:\Users\Alice\.gemini\antigravity-cli\brain\{cid}\.system_generated\logs\transcript.jsonl"
        with (
            mock.patch.object(_remote_probe, "_resolve_agy_brain_sid_dir", return_value=("exists", exp_real)),
            mock.patch.object(_remote_probe, "_resolve_agy_transcript_path", return_value=Path(win_tp_bs)),
            mock.patch.object(_remote_probe, "_resolve_safe_transcript_path", return_value=win_tp_bs),
        ):
            resolved = _remote_probe._resolve_agy_prior_transcript(win_home, cid, wsl=False)
        self.assertEqual(resolved, win_tp_bs)

        # Negative check: transcript under a DIFFERENT conversation dir must still be rejected
        other_tp_bs = r"C:\Users\Alice\.gemini\antigravity-cli\brain\other-cid\.system_generated\logs\transcript.jsonl"
        with (
            mock.patch.object(_remote_probe, "_resolve_agy_brain_sid_dir", return_value=("exists", exp_real)),
            mock.patch.object(_remote_probe, "_resolve_agy_transcript_path", return_value=Path(other_tp_bs)),
            mock.patch.object(_remote_probe, "_resolve_safe_transcript_path", return_value=other_tp_bs),
        ):
            self.assertEqual(_remote_probe._resolve_agy_prior_transcript(win_home, cid, wsl=False), "")


if __name__ == "__main__":
    unittest.main()
