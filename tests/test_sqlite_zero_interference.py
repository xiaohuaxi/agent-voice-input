"""Cross-platform offline behavioral gates for third-party SQLite zero-interference.

Runs on both POSIX and native Windows (via scripts/run_windows_ci_tests.py) with ZERO skips:
- Reads live uncheckpointed WAL data under mode=ro + isolation_level=None + PRAGMA query_only=ON
- Rejects writes and maintenance PRAGMAs and guarantees zero handle leaks on init/query errors
- Verifies host PRAGMA wal_checkpoint(TRUNCATE) immediately returns busy=0 after reader exit
- Verifies _remote_probe._scan_agy_cli_db_for_prior and _query_agy_db_vetoed_cids_for_ids close
  SQLite connections BEFORE any transcript/mtime/realpath filesystem I/O
- Verifies immediate rename & removal of DB and -wal files after reader exit without gc.collect()
- Verifies sidecar/parent Windows reparse rejection, UNC/WSL zero-I/O guards, and skill scripts
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input import _remote_probe  # noqa: E402
from agent_voice_input import diagnose  # noqa: E402
from agent_voice_input import workspace_agy  # noqa: E402
from agent_voice_input import workspace_ctx  # noqa: E402
from agent_voice_input.cancel import CancelToken, OperationCancelled, deadline_after  # noqa: E402


def _create_live_wal_db(db_path: Path, init_sql: str, wal_sql: str) -> sqlite3.Connection:
    """Create a WAL-mode DB and hold a writer connection with live uncheckpointed WAL frames."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    writer = sqlite3.connect(str(db_path), timeout=0.5)
    mode = writer.execute("PRAGMA journal_mode=WAL").fetchone()
    assert mode is not None and str(mode[0]).lower() == "wal", f"WAL not enabled: {mode!r}"
    writer.executescript(init_sql)
    writer.commit()
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.executescript(wal_sql)
    writer.commit()
    wal_file = Path(f"{db_path}-wal")
    assert wal_file.exists() and wal_file.stat().st_size > 0, f"expected live WAL frames: {wal_file}"
    return writer


def _load_extract_corpus_module():
    script_path = REPO_ROOT / ".agents" / "skills" / "manage-hotwords" / "scripts" / "extract_corpus.py"
    spec = importlib.util.spec_from_file_location("avi_extract_corpus_gate", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSqliteZeroInterferenceContracts(unittest.TestCase):
    """Cross-platform zero-skip behavioral gates for all third-party SQLite readonly entrypoints."""

    def test_open_readonly_sqlite_wal_read_query_only_and_immediate_checkpoint_truncate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-sql-wal-") as td:
            db_path = Path(td) / "sub" / "codex.db"
            writer = _create_live_wal_db(
                db_path,
                "CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT); INSERT INTO items VALUES ('a', '1');",
                "INSERT INTO items VALUES ('b', '2');",
            )
            try:
                wal_path = Path(f"{db_path}-wal")
                main_before = db_path.read_bytes()
                wal_size_before = wal_path.stat().st_size

                # Positive control: an open unclosed read cursor DOES block wal_checkpoint(TRUNCATE) (busy=1).
                raw_ctrl = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.1, isolation_level=None)
                try:
                    ctrl_cur = raw_ctrl.execute("SELECT k, v FROM items")
                    ctrl_cur.fetchone()
                    busy_while_open = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    self.assertIsNotNone(busy_while_open)
                    self.assertEqual(int(busy_while_open[0]), 1)
                    ctrl_cur.close()
                finally:
                    raw_ctrl.close()

                # Re-seed WAL frame after positive control
                writer.execute("INSERT INTO items VALUES ('c', '3')")
                writer.commit()
                main_before = db_path.read_bytes()
                wal_size_before = wal_path.stat().st_size
                self.assertGreater(wal_size_before, 0)

                captured_conn: list[sqlite3.Connection] = []
                with workspace_ctx.open_readonly_sqlite(db_path, wsl=False, deadline=deadline_after(2.0)) as ro:
                    self.assertIsNotNone(ro)
                    assert ro is not None
                    captured_conn.append(ro)
                    self.assertIsNone(ro.isolation_level)
                    with contextlib.closing(ro.execute("PRAGMA query_only")) as qcur:
                        self.assertEqual(int((qcur.fetchone() or (0,))[0]), 1)
                    with contextlib.closing(ro.execute("SELECT k, v FROM items ORDER BY k")) as cur:
                        self.assertEqual(cur.fetchall(), [("a", "1"), ("b", "2"), ("c", "3")])
                    with self.assertRaises(sqlite3.OperationalError):
                        ro.execute("INSERT INTO items VALUES ('d', '4')")
                    with self.assertRaises(sqlite3.OperationalError):
                        ro.execute("CREATE TABLE bad (x INT)")

                # Main DB & WAL untouched by readonly read
                self.assertEqual(db_path.read_bytes(), main_before)
                self.assertEqual(wal_path.stat().st_size, wal_size_before)
                # Connection must already be closed upon context exit
                with self.assertRaises(sqlite3.ProgrammingError):
                    captured_conn[0].execute("SELECT 1")
                # Host wal_checkpoint(TRUNCATE) must immediately succeed with busy=0!
                chk = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertIsNotNone(chk)
                self.assertEqual(int(chk[0]), 0)
            finally:
                writer.close()

    def test_open_readonly_sqlite_zero_handle_leak_on_init_and_guard_exceptions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-sql-leak-") as td:
            db_path = Path(td) / "leak.db"
            init_c = sqlite3.connect(str(db_path))
            try:
                init_c.execute("CREATE TABLE t (x INT)")
                init_c.commit()
            finally:
                init_c.close()

            # 1) Exception during PRAGMA query_only inside _open_readonly_sqlite must close conn immediately
            closed_flags: list[bool] = []

            class _FailPragmaConn:
                def execute(self, sql: str):
                    raise sqlite3.OperationalError("simulated pragma failure")

                def close(self) -> None:
                    closed_flags.append(True)

            with mock.patch.object(workspace_ctx.sqlite3, "connect", return_value=_FailPragmaConn()):
                self.assertIsNone(workspace_ctx._open_readonly_sqlite(db_path, wsl=False))
            self.assertEqual(closed_flags, [True])

            closed_flags.clear()
            with mock.patch.object(workspace_ctx.sqlite3, "connect", return_value=_FailPragmaConn()):
                with self.assertRaises(sqlite3.OperationalError):
                    workspace_ctx._open_readonly_sqlite(db_path, wsl=False, raise_on_error=True)
            self.assertEqual(closed_flags, [True])

            # 2) Exception during set_progress_handler inside _guard_readonly_sqlite must still close conn
            guard_closed: list[bool] = []

            class _FailProgressConn:
                def set_progress_handler(self, cb: object, n: int) -> None:
                    if cb is not None:
                        raise RuntimeError("progress setup boom")

                def close(self) -> None:
                    guard_closed.append(True)

            with self.assertRaises(RuntimeError):
                with workspace_ctx._guard_readonly_sqlite(
                    _FailProgressConn(),  # type: ignore[arg-type]
                    deadline=deadline_after(2.0),
                ):
                    pass
            self.assertEqual(guard_closed, [True])

            # 3) Exception during cancel_token.register_abort inside _guard_readonly_sqlite must close conn
            abort_closed: list[bool] = []
            cleared_progress: list[bool] = []

            class _GoodConn:
                def set_progress_handler(self, cb: object, n: int) -> None:
                    if cb is None:
                        cleared_progress.append(True)

                def close(self) -> None:
                    abort_closed.append(True)

            class _FailAbortToken:
                reason = ""

                def is_cancelled(self) -> bool:
                    return False

                def register_abort(self, _cb: object) -> int:
                    raise RuntimeError("abort boom")

                def unregister_abort(self, _hid: int) -> None:
                    pass

            with self.assertRaises(RuntimeError):
                with workspace_ctx._guard_readonly_sqlite(
                    _GoodConn(),  # type: ignore[arg-type]
                    cancel_token=_FailAbortToken(),  # type: ignore[arg-type]
                ):
                    pass
            self.assertEqual(cleared_progress, [True])
            self.assertEqual(abort_closed, [True])

            # 4) Pre-cancelled token raises OperationCancelled without opening sqlite
            tok = CancelToken()
            tok.cancel("test")
            with mock.patch.object(workspace_ctx.sqlite3, "connect", side_effect=AssertionError("should not connect")):
                with self.assertRaises(OperationCancelled):
                    with workspace_ctx.open_readonly_sqlite(db_path, wsl=False, cancel_token=tok, raise_on_error=True):
                        pass

    def test_remote_probe_closes_sqlite_before_transcript_and_mtime_filesystem_io(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-sql-probe-") as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo_target"
            repo.mkdir(parents=True)
            agy_dir = home / ".gemini" / "antigravity-cli"
            db_path = agy_dir / "conversation_summaries.db"

            # Seed 300 rows (>256 fetchmany batch size!) into a live uncheckpointed WAL DB
            init_sql = (
                "CREATE TABLE conversation_summaries ("
                "conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INT, source TEXT, agent_name TEXT);"
            )
            wal_stmts: list[str] = []
            target_uri = json.dumps([repo.resolve().as_uri()])
            for i in range(300):
                cid = f"10000000-0000-4000-8000-{i:012d}"
                wal_stmts.append(
                    f"INSERT INTO conversation_summaries VALUES ('{cid}', '{target_uri}', '', 0, "
                    "'CORTEX_TRAJECTORY_SOURCE_CLI', '');"
                )
            writer = _create_live_wal_db(db_path, init_sql, "\n".join(wal_stmts))
            try:
                # Create transcript for one row so _safe_mtime runs too
                cid0 = "10000000-0000-4000-8000-000000000000"
                tp0 = agy_dir / "brain" / cid0 / ".system_generated" / "logs" / "transcript.jsonl"
                tp0.parent.mkdir(parents=True)
                tp0.write_text(json.dumps({"role": "user", "content": "hello world"}) + "\n", encoding="utf-8")

                opened_conns: list[sqlite3.Connection] = []
                orig_connect = sqlite3.connect

                def _spy_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
                    self.assertTrue(kwargs.get("uri"))
                    self.assertIsNone(kwargs.get("isolation_level"))
                    self.assertLessEqual(float(kwargs.get("timeout", 99.0)), 0.3)
                    c = orig_connect(*args, **kwargs)  # type: ignore[arg-type]
                    opened_conns.append(c)
                    return c

                probe_events: list[tuple[str, bool, int]] = []
                orig_resolve_tp = _remote_probe._resolve_agy_prior_transcript

                def _spy_resolve_tp(h: Path, cid: str, *, wsl: bool = False) -> str:
                    if not probe_events:
                        self.assertEqual(len(opened_conns), 1)
                        # Connection MUST already be closed before first transcript probe!
                        is_closed = False
                        try:
                            opened_conns[0].execute("SELECT 1")
                        except sqlite3.ProgrammingError:
                            is_closed = True
                        chk = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        probe_events.append(("resolve_tp", is_closed, int(chk[0]) if chk else -1))
                    return orig_resolve_tp(h, cid, wsl=wsl)

                budget = _remote_probe._PriorScanBudget(max_scan_sec=5.0)
                with (
                    mock.patch.object(sqlite3, "connect", side_effect=_spy_connect),
                    mock.patch.object(_remote_probe, "_resolve_agy_prior_transcript", side_effect=_spy_resolve_tp),
                ):
                    cands, vetoed, status = _remote_probe._scan_agy_cli_db_for_prior(
                        str(repo), home, wsl=False, budget=budget
                    )
                self.assertEqual(status, "ok")
                self.assertEqual(len(cands), 1)
                self.assertEqual(cands[0]["session_id"], cid0)
                self.assertEqual(probe_events, [("resolve_tp", True, 0)])

                # Also verify _query_agy_db_vetoed_cids_for_ids closes connection BEFORE _classify_agy_db_row_veto
                opened_conns.clear()
                classify_events: list[bool] = []
                orig_classify = _remote_probe._classify_agy_db_row_veto

                def _spy_classify(*args: object, **kwargs: object):
                    if not classify_events:
                        self.assertEqual(len(opened_conns), 1)
                        is_closed = False
                        try:
                            opened_conns[0].execute("SELECT 1")
                        except sqlite3.ProgrammingError:
                            is_closed = True
                        classify_events.append(is_closed)
                    return orig_classify(*args, **kwargs)  # type: ignore[arg-type]

                budget2 = _remote_probe._PriorScanBudget(max_scan_sec=5.0)
                with (
                    mock.patch.object(sqlite3, "connect", side_effect=_spy_connect),
                    mock.patch.object(_remote_probe, "_classify_agy_db_row_veto", side_effect=_spy_classify),
                ):
                    _v, matched_cwds, ok_v = _remote_probe._query_agy_db_vetoed_cids_for_ids(
                        db_path, [cid0], target_cwd=str(repo), home=home, wsl=False, budget=budget2
                    )
                self.assertTrue(ok_v)
                self.assertIn(cid0, matched_cwds)
                self.assertEqual(classify_events, [True])
            finally:
                writer.close()

    def test_immediate_rename_and_remove_without_gc_collect(self) -> None:
        """On Windows and POSIX, DB and -wal must be immediately renameable/deletable without gc.collect()."""
        with tempfile.TemporaryDirectory(prefix="avi-sql-rename-") as td:
            root = Path(td)
            for label in ("workspace_ctx", "remote_probe"):
                db_path = root / f"{label}.db"
                writer = _create_live_wal_db(
                    db_path,
                    "CREATE TABLE t (v TEXT); INSERT INTO t VALUES ('a');",
                    "INSERT INTO t VALUES ('b');",
                )
                try:
                    if label == "workspace_ctx":
                        with workspace_ctx.open_readonly_sqlite(db_path, wsl=False, deadline=deadline_after(2.0)) as conn:
                            self.assertIsNotNone(conn)
                            assert conn is not None
                            with contextlib.closing(conn.execute("SELECT COUNT(*) FROM t")) as cur:
                                self.assertEqual(int((cur.fetchone() or (0,))[0]), 2)
                    else:
                        budget = _remote_probe._PriorScanBudget(max_scan_sec=5.0)
                        with _remote_probe._open_remote_readonly_sqlite(db_path, wsl=False, budget=budget) as conn:
                            with contextlib.closing(conn.execute("SELECT COUNT(*) FROM t")) as cur:
                                self.assertEqual(int((cur.fetchone() or (0,))[0]), 2)
                    # Host can truncate immediately before closing writer
                    chk = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    self.assertIsNotNone(chk)
                    self.assertEqual(int(chk[0]), 0)
                finally:
                    writer.close()

                # Without calling gc.collect(), immediately rename DB and remove DB + any leftover -wal/-shm
                renamed = root / f"{label}_renamed.db"
                os.rename(db_path, renamed)
                self.assertTrue(renamed.exists())
                for sfx in ("-wal", "-shm"):
                    sc = Path(f"{db_path}{sfx}")
                    if sc.exists():
                        os.remove(sc)
                os.remove(renamed)
                self.assertFalse(renamed.exists())

    def test_remote_probe_reparse_sidecar_unc_wsl_and_diagnose_extract_corpus_guards(self) -> None:
        # 1) _remote_probe._open_remote_readonly_sqlite rejects UNC, WSL /mnt/, and Windows reparse parent/sidecars
        budget = _remote_probe._PriorScanBudget(max_scan_sec=2.0)
        with mock.patch.object(_remote_probe.os, "lstat", side_effect=AssertionError("must not lstat unsafe path")):
            with self.assertRaises(OSError):
                with _remote_probe._open_remote_readonly_sqlite(Path(r"\\server\share\db.sqlite"), wsl=False, budget=budget):
                    pass
            with self.assertRaises(OSError):
                with _remote_probe._open_remote_readonly_sqlite(Path("/mnt/c/Users/dev/db.sqlite"), wsl=True, budget=budget):
                    pass

        with tempfile.TemporaryDirectory(prefix="avi-sql-guards-") as td:
            root = Path(td)
            sub = root / "agy"
            db_path = sub / "conversation_summaries.db"
            writer = _create_live_wal_db(
                db_path,
                "CREATE TABLE conversation_summaries (conversation_id TEXT, nesting_depth INT, parent_conversation_id TEXT, agent_name TEXT, workspace_uris TEXT, last_modified_time TEXT);",
                "INSERT INTO conversation_summaries VALUES ('cid-1', 0, '', '', '[]', '2026-12-18T10:00:00Z');",
            )
            try:
                real_lstat = os.lstat
                # Parent dir NTFS junction -> rejected before touching db_path
                def _parent_junction_lstat(p: object) -> object:
                    if os.fspath(p) == os.fspath(sub):  # type: ignore[arg-type]
                        return SimpleNamespace(st_mode=(stat.S_IFDIR | 0o755), st_reparse_tag=0xA0000003)
                    return real_lstat(p)  # type: ignore[arg-type]

                with mock.patch.object(_remote_probe.os, "lstat", side_effect=_parent_junction_lstat):
                    with self.assertRaises(OSError):
                        with _remote_probe._open_remote_readonly_sqlite(db_path, wsl=False, budget=budget):
                            pass

                # Sidecar -wal reparse -> rejected
                wal_path = Path(f"{db_path}-wal")
                def _wal_reparse_lstat(p: object) -> object:
                    if os.fspath(p) == os.fspath(wal_path):  # type: ignore[arg-type]
                        return SimpleNamespace(st_mode=(stat.S_IFREG | 0o600), st_reparse_tag=0xA000000C)
                    return real_lstat(p)  # type: ignore[arg-type]

                with mock.patch.object(_remote_probe.os, "lstat", side_effect=_wal_reparse_lstat):
                    with self.assertRaises(OSError):
                        with _remote_probe._open_remote_readonly_sqlite(db_path, wsl=False, budget=budget):
                            pass
            finally:
                writer.close()

            # 2) diagnose.probe_optional_legacy_codex_sqlite blocks UNC / WSL /mnt/ BEFORE os.path.lexists()
            with mock.patch.object(diagnose.os.path, "lexists", side_effect=AssertionError("must not lexists unsafe path")):
                self.assertIsNone(diagnose.probe_optional_legacy_codex_sqlite(Path(r"\\server\share\rt")))
                with mock.patch.object(diagnose, "_effective_is_wsl", return_value=True):
                    self.assertIsNone(diagnose.probe_optional_legacy_codex_sqlite(Path("/mnt/c/rt")))

            # 3) extract_corpus._open_agy_readonly_sqlite handles # and % in paths via Path.as_uri() and blocks writes & UNC
            ec = _load_extract_corpus_module()
            special_dir = root / "dir #1 %20"
            special_db = special_dir / "conversation_summaries.db"
            sw = _create_live_wal_db(
                special_db,
                "CREATE TABLE conversation_summaries (conversation_id TEXT, nesting_depth INT, parent_conversation_id TEXT, agent_name TEXT, workspace_uris TEXT, last_modified_time TEXT);",
                "INSERT INTO conversation_summaries VALUES ('cid-s', 0, '', '', '[]', '2026-12-18T10:00:00Z');",
            )
            try:
                with ec._open_agy_readonly_sqlite(special_db) as ro:
                    self.assertIsNone(ro.isolation_level)
                    with contextlib.closing(ro.execute("PRAGMA query_only")) as qcur:
                        self.assertEqual(int((qcur.fetchone() or (0,))[0]), 1)
                    with contextlib.closing(ro.execute("SELECT conversation_id FROM conversation_summaries")) as cur:
                        self.assertEqual(cur.fetchall(), [("cid-s",)])
                    with self.assertRaises(sqlite3.OperationalError):
                        ro.execute("DELETE FROM conversation_summaries")
                chk = sw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertIsNotNone(chk)
                self.assertEqual(int(chk[0]), 0)
            finally:
                sw.close()

            res_unc = ec.collect_agy("h", Path(r"\\server\share\agy"), "2026-01-01", "2026-12-31", "2026-12-01", (), ())
            self.assertEqual(res_unc["status"], "error")


if __name__ == "__main__":
    unittest.main()
