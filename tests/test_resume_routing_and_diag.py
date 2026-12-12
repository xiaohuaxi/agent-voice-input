"""Offline unit tests for agy /resume routing, full-UUID live recovery, and diag matched_by."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Mapping
from unittest import mock
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import diagnose as diag_mod  # noqa: E402
from agent_voice_input import session_ctx as sctx  # noqa: E402
from agent_voice_input import session_discovery as sdisc  # noqa: E402
from agent_voice_input import session_registry as sreg  # noqa: E402
from agent_voice_input._tmux import (  # noqa: E402
    TmuxClientInfo,
    TmuxPaneInfo,
    TmuxServerSnapshot,
)
from agent_voice_input.config import Config, redact_secrets  # noqa: E402
from agent_voice_input.control_ipc import append_diag_record  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    PipelineResult,
    build_pipeline_summary,
)
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_model import SessionSnapshot, parse_window_title_hint  # noqa: E402
from agent_voice_input.session_registry import (  # noqa: E402
    _lookup_in_registry_detailed,
    write_session_registry_entry,
)
from agent_voice_input.workspace_ctx import KNOWN_MATCHED_BY, SessionMatch  # noqa: E402
from agent_voice_input.workspace_grokbot import GROKBOT_MATCHED_BY  # noqa: E402


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    comm: str,
    ppid: int = 1,
    pgrp: int | None = None,
    tpgid: int | None = None,
    cmdline: list[str] | tuple[str, ...] = (),
    cwd: str = "",
    fds: Mapping[str, str] | None = None,
    create_fd_dir: bool = True,
) -> Path:
    eff_pgrp = pid if pgrp is None else pgrp
    eff_tpgid = eff_pgrp if tpgid is None else tpgid
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    if create_fd_dir:
        (pdir / "fd").mkdir(parents=True, exist_ok=True)
    stat_line = (
        f"{pid} ({comm}) S {ppid} {eff_pgrp} {eff_pgrp} 0 {eff_tpgid} "
        "0 0 0 0 0 0 0 0 0 20 0 1 0 100\n"
    )
    (pdir / "stat").write_text(stat_line, encoding="utf-8")
    (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    if cmdline:
        (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in cmdline) + b"\x00")
    if cwd:
        cur_cwd = pdir / "cwd"
        if cur_cwd.is_symlink() or cur_cwd.exists():
            cur_cwd.unlink()
        os.symlink(cwd, cur_cwd)
    for fd_num, target in (fds or {}).items():
        fd_link = pdir / "fd" / str(fd_num)
        if fd_link.is_symlink() or fd_link.exists():
            fd_link.unlink()
        os.symlink(target, fd_link)
    return pdir


def _write_agy_session(
    home: Path,
    cid: str,
    cwd: str,
    user_text: str,
    *,
    create_lock: bool = True,
    subagent: bool = False,
    mtime: float = 2000.0,
) -> tuple[Path, Path]:
    presence = home / ".gemini" / "antigravity-cli" / "presence"
    presence.mkdir(parents=True, exist_ok=True)
    lock_file = presence / f"{cid}.lock"
    if create_lock:
        lock_file.write_text("", encoding="utf-8")
        os.utime(lock_file, (mtime, mtime))
    logs = home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    tp = logs / "transcript.jsonl"
    if subagent:
        row = {
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] timestamp=2026-12-11T00:00:00Z sender=parent-id content=subagent task",
        }
    else:
        row = {
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": (
                f"<user_information>\nCommand Working Directory: {cwd}\n</user_information>\n"
                f"<USER_REQUEST>{user_text}</USER_REQUEST>"
            ),
        }
    tp.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    os.utime(tp, (mtime, mtime))
    return lock_file, tp


def _write_codex_rollout(home: Path, sid: str, cwd: str, user_text: str, mtime: float) -> Path:
    rdir = home / ".codex" / "sessions" / "2026" / "12" / "11"
    rdir.mkdir(parents=True, exist_ok=True)
    rfile = rdir / f"rollout-2026-12-11T10-00-00-{sid}.jsonl"
    lines = [
        json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": cwd}}),
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": user_text}]},
                },
            },
            ensure_ascii=False,
        ),
    ]
    rfile.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(rfile, (mtime, mtime))
    return rfile


def _write_claude_jsonl(home: Path, sid: str, cwd: str, user_text: str, mtime: float) -> Path:
    enc = "".join(ch if ch.isalnum() else "-" for ch in cwd)
    pdir = home / ".claude" / "projects" / enc
    pdir.mkdir(parents=True, exist_ok=True)
    jfile = pdir / f"{sid}.jsonl"
    rec = {
        "type": "user",
        "isSidechain": False,
        "sessionId": sid,
        "cwd": cwd,
        "message": {"role": "user", "content": user_text},
    }
    jfile.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    os.utime(jfile, (mtime, mtime))
    return jfile


class AgyResumeGapATests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        orig_run = subprocess.run

        def _block_host_ps(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if cmd and Path(str(cmd[0])).name == "ps":
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            return orig_run(cmd, *args, **kwargs)

        for p in (
            mock.patch("agent_voice_input.session_discovery.subprocess.run", side_effect=_block_host_ps),
            mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)
    def test_macos_window_tty_agy_in_process_resume_switches_to_b_via_tty_ps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt = root / "home", root / "rt"
            proj = root / "repo"
            for d in (home, rt, proj):
                d.mkdir(parents=True)

            cid_a = "aaaa1111-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "旧会话A", mtime=1000.0)
            lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj), "新会话B", mtime=2000.0)
            pid_p = 4242

            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty="/dev/ttys905",
                agent_pid=pid_p,
            )

            # macOS non-/proc: proc_root exists as a non-existent path (like /proc on macOS)
            missing_proc = root / "no_proc"
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=missing_proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )

            def fake_flock_held(lp: Path) -> bool:
                return lp.name == f"{cid_b}.lock"

            with (
                mock.patch.object(sreg, "_is_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", side_effect=fake_flock_held),
                mock.patch.object(
                    sreg,
                    "_list_tty_processes_detailed",
                    return_value=(
                        {pid_p},
                        [(pid_p, "agy")],
                        False,
                        {pid_p: 1500.0},
                        {pid_p: ["agy"]},
                        [(pid_p, 1, "agy", 1500.0, ["agy"])],
                    ),
                ),
                mock.patch.object(
                    sreg,
                    "_query_pids_open_files_and_cwds",
                    return_value=({pid_p: [str(lock_b)]}, {pid_p: str(proj)}),
                ),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_and_cwds",
                    return_value=({pid_p: [str(lock_b)]}, {pid_p: str(proj)}),
                ),
                mock.patch.object(tracker, "_find_tty_ssh_target", return_value=None),
            ):
                hit = tracker.resolve_session(
                    f"agy · ~/repo [#{cid_a[:8]}]",
                    window_tty="/dev/ttys905",
                )
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual((hit.cli, hit.session_id, hit.matched_by), ("agy", cid_b, "tty_ps"))
            self.assertTrue(lock_a.is_file())

    def test_macos_nonproc_owner_pid_lsof_blocks_tab2_reopen_a_and_unobserved_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt = root / "home", root / "rt"
            proj = root / "repo"
            for d in (home, rt, proj):
                d.mkdir(parents=True)

            cid_a = "aaaa1111-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "旧会话A", mtime=1000.0)
            lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj), "新会话B", mtime=2000.0)
            pid_p = 4242

            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty="/dev/ttys905",
                agent_pid=pid_p,
            )

            missing_proc = root / "no_proc"
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=missing_proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )

            # Tab 2's PID Q concurrently reopened A so flock(lock_a) is True,
            # while lsof for Tab 1's PID P shows P only holds lock_b (NOT lock_a).
            with (
                mock.patch.object(sreg, "_is_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({pid_p: [str(lock_b)]}, {pid_p: str(proj)}, {pid_p}),
                ),
                mock.patch.object(
                    sreg,
                    "_list_tty_processes_detailed",
                    return_value=(
                        {pid_p},
                        [(pid_p, "agy")],
                        False,
                        {pid_p: 1500.0},
                        {pid_p: ["agy"]},
                        [(pid_p, 1, "agy", 1500.0, ["agy"])],
                    ),
                ),
                mock.patch.object(
                    sreg,
                    "_query_pids_open_files_and_cwds",
                    return_value=({pid_p: [str(lock_b)]}, {pid_p: str(proj)}),
                ),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_and_cwds",
                    return_value=({pid_p: [str(lock_b)]}, {pid_p: str(proj)}),
                ),
                mock.patch.object(tracker, "_find_tty_ssh_target", return_value=None),
            ):
                hit = tracker.resolve_session(
                    f"agy · ~/repo [#{cid_a[:8]}]",
                    window_tty="/dev/ttys905",
                )
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual((hit.cli, hit.session_id, hit.matched_by), ("agy", cid_b, "tty_ps"))

            # When lsof confirms P still holds lock_a, _inspect_agy_root_meta returns "valid".
            with (
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({pid_p: [str(lock_a)]}, {pid_p: str(proj)}, {pid_p}),
                ),
            ):
                st_ok, cwd_ok, _ = sdisc._inspect_agy_root_meta(
                    cid_a, home, missing_proc, owner_pid=pid_p
                )
            self.assertEqual(st_ok, "valid")
            self.assertEqual(cwd_ok, str(proj))

            # When lsof fails/times out (pid_p not in observed_pids), fail closed as "owner_unverified".
            with (
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({}, {}, set()),
                ),
            ):
                st_unobs, _, _ = sdisc._inspect_agy_root_meta(
                    cid_a, home, missing_proc, owner_pid=pid_p
                )
            self.assertEqual(st_unobs, "owner_unverified")

            # NUL byte in cid_low is rejected cleanly without raising ValueError.
            self.assertEqual(
                sdisc._inspect_agy_root_meta("bad\x00cid", home, missing_proc)[0],
                "invalid",
            )

    def test_macos_nonproc_lsof_unobserved_end_to_end_resolve_session_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt = root / "home", root / "rt"
            proj = root / "repo"
            for d in (home, rt, proj):
                d.mkdir(parents=True)

            cid_a = "aaaa1111-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            _lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "旧会话A", mtime=1000.0)
            _lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj), "新会话B", mtime=2000.0)
            pid_p = 4242

            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty="/dev/ttys905",
                agent_pid=pid_p,
            )

            missing_proc = root / "no_proc"
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=missing_proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )

            # Tab 1 live PID P switched A -> B while Tab 2 PID Q holds lock_a (global flock=True).
            # When lsof times out/fails (observed_pids empty), resolve_session MUST fail closed to None
            # and MUST NOT bypass via title disk lookup + global flock back to A!
            with (
                mock.patch.object(sreg, "_is_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({}, {}, set()),
                ),
                mock.patch.object(
                    sreg,
                    "_list_tty_processes_detailed",
                    return_value=(
                        {pid_p},
                        [(pid_p, "agy")],
                        False,
                        {pid_p: 1500.0},
                        {pid_p: ["agy"]},
                        [(pid_p, 1, "agy", 1500.0, ["agy"])],
                    ),
                ),
                mock.patch.object(
                    sreg,
                    "_query_pids_open_files_and_cwds",
                    return_value=({}, {}),
                ),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_and_cwds",
                    return_value=({}, {}),
                ),
                mock.patch.object(tracker, "_find_tty_ssh_target", return_value=None),
            ):
                self.assertIsNone(
                    tracker.resolve_session(
                        f"agy · ~/repo [#{cid_a[:8]}]",
                        window_tty="/dev/ttys905",
                    )
                )
                self.assertIsNone(
                    tracker.resolve_session(
                        f"run-agy-yolo --conversation={cid_a}",
                        window_tty="/dev/ttys905",
                    )
                )
                self.assertIsNone(
                    tracker.resolve_session(f"agy · ~/repo [#{cid_a[:8]}]")
                )

            # Same lsof failure inside an active tmux pane title MUST NOT bypass via Stage 1a disk
            # lookup OR Stage 2b global presence/*.lock fallback when ps enumerates live PID P.
            tmux_snap = TmuxServerSnapshot(
                clients=(TmuxClientInfo("$0", "@0", "%0", 6000.0, "/dev/ttys901", 400, True, "/tmp/m.sock"),),
                panes=(
                    TmuxPaneInfo(
                        "%0",
                        "$0",
                        "@0",
                        True,
                        True,
                        500,
                        "/dev/ttys905",
                        "/tmp/m.sock",
                        str(proj),
                        f"agy · ~/repo [#{cid_a[:8]}]",
                    ),
                ),
            )
            tracker_tm = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=missing_proc,
                tmux_probe_fn=lambda: tmux_snap,
            )
            pane_ps_rows = (
                {pid_p},
                [(pid_p, "agy")],
                False,
                {pid_p: 1500.0},
                {pid_p: ["agy"]},
                [(pid_p, 1, "agy", 1500.0, ["agy"])],
            )
            with (
                mock.patch.object(sreg, "_is_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(sctx, "_is_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({}, {}, set()),
                ),
                mock.patch.object(
                    sctx,
                    "_list_tty_processes_detailed",
                    return_value=pane_ps_rows,
                ) as mock_pane_ps,
                mock.patch.object(
                    sctx,
                    "_query_pids_open_files_and_cwds",
                    return_value=({}, {pid_p: str(proj)}),
                ) as mock_pane_open,
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_and_cwds",
                    return_value=({}, {}),
                ) as mock_disc_open,
                mock.patch.object(tracker_tm, "_find_tty_ssh_target", return_value=None),
            ):
                self.assertIsNone(
                    tracker_tm.resolve_session(
                        "tmux",
                        window_tty="/dev/ttys901",
                    )
                )
                mock_pane_ps.assert_called()
                mock_pane_open.assert_called()
                mock_disc_open.assert_called_with((pid_p,), missing_proc)

            # Positive PID lock evidence inside Stage 2b still succeeds even when Stage 1a was unverified.
            with (
                mock.patch.object(sreg, "_is_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(sctx, "_is_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({}, {}, set()),
                ),
                mock.patch.object(
                    sctx,
                    "_list_tty_processes_detailed",
                    return_value=pane_ps_rows,
                ),
                mock.patch.object(
                    sctx,
                    "_query_pids_open_files_and_cwds",
                    return_value=({pid_p: [str(_lock_b)]}, {pid_p: str(proj)}),
                ),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_and_cwds",
                    return_value=({pid_p: [str(_lock_b)]}, {pid_p: str(proj)}),
                ),
                mock.patch.object(tracker_tm, "_find_tty_ssh_target", return_value=None),
            ):
                hit_pos = tracker_tm.resolve_session(
                    "tmux",
                    window_tty="/dev/ttys901",
                )
            self.assertIsNotNone(hit_pos)
            assert hit_pos is not None
            self.assertEqual((hit_pos.cli, hit_pos.session_id, hit_pos.matched_by), ("agy", cid_b, "tmux_proc_scan"))

    def test_linux_agy_in_process_resume_no_tty_beats_bg_tmux_and_blocks_tab2_reopen_a(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            proj = root / "repo"
            for d in (home, rt, proj, proc):
                d.mkdir(parents=True)

            pts_tab1 = root / "pts_5"
            pts_tab2 = root / "pts_6"
            pts_tmux = root / "pts_9"
            for p, mt in ((pts_tab1, 2000.0), (pts_tab2, 2100.0), (pts_tmux, 9000.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            cid_a = "aaaa1111-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            cx_tmux = "0196cccc-3333-7000-8000-333333333333"
            lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "旧会话A", mtime=1000.0)
            lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj), "新会话B", mtime=2000.0)
            f_cx_tmux = _write_codex_rollout(home, cx_tmux, str(proj), "后台tmux Codex", mtime=9000.0)

            # Tab 1: agy PID 501 switched from A -> B (holds lock_b, released lock_a)
            _write_fake_proc(
                proc,
                501,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_tab1), "3": str(lock_b)},
            )
            # Tab 2: another agy PID 502 reopened A concurrently (holds lock_a!)
            _write_fake_proc(
                proc,
                502,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_tab2), "3": str(lock_a)},
            )
            # Background tmux with newer activity running Codex
            _write_fake_proc(proc, 400, comm="tmux", ppid=1, cwd=str(proj))
            _write_fake_proc(proc, 700, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts_tmux)})
            _write_fake_proc(
                proc,
                701,
                comm="codex",
                ppid=700,
                cwd=str(proj),
                cmdline=["codex"],
                fds={"0": str(pts_tmux), "3": str(f_cx_tmux)},
            )

            # Tab 1's stale registry entry for A still records agent_pid=501
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_tab1),
                agent_pid=501,
            )

            def fake_probe() -> TmuxServerSnapshot:
                return TmuxServerSnapshot(
                    clients=(TmuxClientInfo("$0", "@0", "%0", 9000.0, "/dev/pts/901", 400, True, "/tmp/bg.sock"),),
                    panes=(
                        TmuxPaneInfo("%0", "$0", "@0", True, True, 700, str(pts_tmux), "/tmp/bg.sock", str(proj), "codex"),
                    ),
                )

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=fake_probe,
            )

            # 1. WSL2 / Linux without window_tty: MUST hit B (neither Tab 2's A nor background tmux Codex!)
            hit_no_tty = tracker.resolve_session(f"agy · ~/repo [#{cid_a[:8]}]")
            self.assertIsNotNone(hit_no_tty)
            assert hit_no_tty is not None
            self.assertEqual((hit_no_tty.cli, hit_no_tty.session_id, hit_no_tty.matched_by), ("agy", cid_b, "proc_scan"))

            # 2. Linux with window_tty=pts_tab1: owner_pid check rejects Tab 2's A -> falls through to tty_ps -> B!
            hit_tty = tracker.resolve_session(
                f"agy · ~/repo [#{cid_a[:8]}]",
                window_tty=str(pts_tab1),
            )
            self.assertIsNotNone(hit_tty)
            assert hit_tty is not None
            self.assertEqual((hit_tty.cli, hit_tty.session_id, hit_tty.matched_by), ("agy", cid_b, "tty_ps"))

            # 3. Window descendant SSH veto MUST NOT be bypassed by same-PID lock switch!
            _write_fake_proc(proc, 5000, comm="alacritty", ppid=1, cwd=str(proj), cmdline=["alacritty"])
            _write_fake_proc(
                proc,
                5001,
                comm="ssh",
                ppid=5000,
                pgrp=5001,
                tpgid=5001,
                cwd=str(proj),
                cmdline=["ssh", "unlisted-box"],
            )
            hit_ssh = tracker.resolve_session(
                f"agy · ~/repo [#{cid_a[:8]}]",
                window_pid=5000,
            )
            self.assertIsNone(hit_ssh)
            self.assertTrue(tracker.last_sync_remote_vetoed)

            # 4. Strict scope (allow_unscoped_fallback=False) with foreground SSH child
            #    MUST NOT run no-TTY live agy PID follow or return any local match!
            hit_strict_ssh = tracker.resolve_session(
                f"agy · ~/repo [#{cid_a[:8]}]",
                window_pid=5000,
                allow_unscoped_fallback=False,
            )
            self.assertIsNone(hit_strict_ssh)

    def test_invalid_agy_records_never_flagged_as_stale_exited_and_ambiguous_locks_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            proj = root / "repo"
            for d in (home, rt, proj, proc):
                d.mkdir(parents=True)

            # 1. Subagent transcript -> invalid, NOT stale_exited
            cid_sub = "1111aaaa-1111-4111-8111-111111111111"
            _lock_sub, tp_sub = _write_agy_session(home, cid_sub, str(proj), "", create_lock=False, subagent=True)
            _write_fake_proc(proc, 601, comm="agy", ppid=1, cwd=str(proj), cmdline=["agy"])
            write_session_registry_entry(
                rt, cli="agy", session_id=cid_sub, jsonl_path=str(tp_sub), cwd=str(proj), agent_pid=601
            )
            hint_sub = parse_window_title_hint(f"agy [#{cid_sub[:8]}]")
            assert hint_sub is not None
            hit_sub, stale_sub = _lookup_in_registry_detailed(hint_sub, [rt], home, proc)
            self.assertIsNone(hit_sub)
            self.assertFalse(stale_sub)

            # 2. WSL unsafe jsonl_path (/mnt/c/...) -> invalid, NOT stale_exited
            cid_wsl = "2222bbbb-2222-4222-8222-222222222222"
            _write_agy_session(home, cid_wsl, str(proj), "root", create_lock=False)
            _write_fake_proc(proc, 602, comm="agy", ppid=1, cwd=str(proj), cmdline=["agy"])
            sdir = rt / "sessions"
            sdir.mkdir(parents=True, exist_ok=True)
            os.chmod(sdir, 0o700)
            wsl_reg = sdir / f"agy-{cid_wsl[:8]}.json"
            wsl_reg.write_text(
                json.dumps(
                    {
                        "cli": "agy",
                        "session_id": cid_wsl,
                        "jsonl_path": "/mnt/c/Users/evil/transcript.jsonl",
                        "cwd": str(proj),
                        "agent_pid": 602,
                        "updated_at": 1000.0,
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(wsl_reg, 0o600)
            # Confirm the file passes trusted-reader permission checks before testing the WSL path guard.
            self.assertIsNotNone(sreg._read_trusted_registry_json(wsl_reg))
            hint_wsl = parse_window_title_hint(f"agy [#{cid_wsl[:8]}]")
            assert hint_wsl is not None
            with mock.patch.object(sreg, "_effective_is_wsl", return_value=True):
                hit_wsl, stale_wsl = _lookup_in_registry_detailed(hint_wsl, [rt], home, proc)
            self.assertIsNone(hit_wsl)
            self.assertFalse(stale_wsl)

            # 3. Unobservable /proc/<pid>/fd (no fd dir) -> owner_unverified, NOT stale_exited
            cid_unobs = "3333cccc-3333-4333-8333-333333333333"
            _lock_u, tp_u = _write_agy_session(home, cid_unobs, str(proj), "root", create_lock=True)
            _write_fake_proc(
                proc, 603, comm="agy", ppid=1, cwd=str(proj), cmdline=["agy"], create_fd_dir=False
            )
            write_session_registry_entry(
                rt, cli="agy", session_id=cid_unobs, jsonl_path=str(tp_u), cwd=str(proj), agent_pid=603
            )
            hint_unobs = parse_window_title_hint(f"agy [#{cid_unobs[:8]}]")
            assert hint_unobs is not None
            unver_u: list[bool] = []
            hit_u, stale_u = _lookup_in_registry_detailed(
                hint_unobs, [rt], home, proc, agy_owner_unverified_out=unver_u
            )
            self.assertIsNone(hit_u)
            self.assertFalse(stale_u)
            self.assertEqual(unver_u, [True])

            # 4. Corrupted JSON registry file -> neither hit nor stale_exited
            cid_bad = "4444dddd-4444-4444-8444-444444444444"
            (sdir / f"agy-{cid_bad[:8]}.json").write_text("{corrupt", encoding="utf-8")
            hint_bad = parse_window_title_hint(f"agy [#{cid_bad[:8]}]")
            assert hint_bad is not None
            hit_bad, stale_bad = _lookup_in_registry_detailed(hint_bad, [rt], home, proc)
            self.assertIsNone(hit_bad)
            self.assertFalse(stale_bad)

            # 5. Live non-tmux agy PID holding 2 distinct root locks (with tty recorded):
            #    stay fail-closed (hit=None, saw_stale_exited=False) AND resolve_session returns None!
            cid_old = "5555eeee-5555-4555-8555-555555555555"
            cid_b1 = "6666ffff-6666-4666-8666-666666666666"
            cid_b2 = "7777aaaa-7777-4777-8777-777777777777"
            pts_amb = root / "pts_amb"
            pts_amb.write_text("", encoding="utf-8")
            _lock_old, tp_old = _write_agy_session(home, cid_old, str(proj), "old", create_lock=False)
            lock_b1, _ = _write_agy_session(home, cid_b1, str(proj), "b1", create_lock=True)
            lock_b2, _ = _write_agy_session(home, cid_b2, str(proj), "b2", create_lock=True)
            _write_fake_proc(
                proc,
                604,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_amb), "3": str(lock_b1), "4": str(lock_b2)},
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_old,
                jsonl_path=str(tp_old),
                cwd=str(proj),
                tty=str(pts_amb),
                agent_pid=604,
            )
            hint_amb = parse_window_title_hint(f"agy [#{cid_old[:8]}]")
            assert hint_amb is not None
            unres_amb: list[bool] = []
            hit_amb, stale_amb = _lookup_in_registry_detailed(
                hint_amb,
                [rt],
                home,
                proc,
                follow_live_agy_pid=True,
                agy_switch_unresolved_out=unres_amb,
            )
            self.assertIsNone(hit_amb)
            self.assertFalse(stale_amb)
            self.assertEqual(unres_amb, [True])

            # 6. Live non-tmux agy PID with 0 locks: stay fail-closed (hit=None, saw_stale_exited=False)
            #    AND end-to-end resolve_session returns None even with an active background tmux!
            cid_zero = "8888bbbb-8888-4888-8888-888888888888"
            _lock_z, tp_z = _write_agy_session(home, cid_zero, str(proj), "zero", create_lock=False)
            pts_z1 = root / "pts_z1"
            pts_z2 = root / "pts_z2"
            pts_bg_tm = root / "pts_bg_tm"
            for p, mt in ((pts_z1, 2000.0), (pts_z2, 2100.0), (pts_bg_tm, 9000.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))
            _write_fake_proc(proc, 605, comm="agy", ppid=1, cwd=str(proj), cmdline=["agy"], fds={"0": str(pts_z1)})
            write_session_registry_entry(
                rt, cli="agy", session_id=cid_zero, jsonl_path=str(tp_z), cwd=str(proj), tty=str(pts_z1), agent_pid=605
            )
            hint_z = parse_window_title_hint(f"agy [#{cid_zero[:8]}]")
            assert hint_z is not None
            unres_z: list[bool] = []
            hit_z, stale_z = _lookup_in_registry_detailed(
                hint_z,
                [rt],
                home,
                proc,
                follow_live_agy_pid=True,
                agy_switch_unresolved_out=unres_z,
            )
            self.assertIsNone(hit_z)
            self.assertFalse(stale_z)
            self.assertEqual(unres_z, [True])

            # Active background tmux with Codex MUST NOT be hijacked by either 0-lock or 2-lock live agy!
            cx_bg = "0196dddd-4444-7000-8000-444444444444"
            f_cx_bg = _write_codex_rollout(home, cx_bg, str(proj), "后台tmux Codex", mtime=9000.0)
            _write_fake_proc(proc, 410, comm="tmux", ppid=1, cwd=str(proj))
            _write_fake_proc(proc, 710, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts_bg_tm)})
            _write_fake_proc(
                proc,
                711,
                comm="codex",
                ppid=710,
                cwd=str(proj),
                cmdline=["codex"],
                fds={"0": str(pts_bg_tm), "3": str(f_cx_bg)},
            )
            bg_snap = TmuxServerSnapshot(
                clients=(TmuxClientInfo("$0", "@0", "%0", 9000.0, "/dev/pts/901", 410, True, "/tmp/bg2.sock"),),
                panes=(
                    TmuxPaneInfo("%0", "$0", "@0", True, True, 710, str(pts_bg_tm), "/tmp/bg2.sock", str(proj), "codex"),
                ),
            )
            tracker_bg = SessionTracker(
                home_dir=home, runtime_dir=rt, proc_root=proc, tmux_probe_fn=lambda: bg_snap
            )
            self.assertIsNone(tracker_bg.resolve_session(f"agy · ~/repo [#{cid_zero[:8]}]"))
            self.assertIsNone(tracker_bg.resolve_session(f"agy · ~/repo [#{cid_old[:8]}]"))

            # 7. Live agy PID whose TTY no longer matches rec.tty -> follow skipped, hit=None, stale=True
            cid_tm = "9999cccc-9999-4999-8999-999999999999"
            _lock_tm, tp_tm = _write_agy_session(home, cid_tm, str(proj), "tm", create_lock=False)
            _write_fake_proc(
                proc,
                606,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_z2), "3": str(lock_b1)},
            )
            write_session_registry_entry(
                rt, cli="agy", session_id=cid_tm, jsonl_path=str(tp_tm), cwd=str(proj), tty=str(pts_z1), agent_pid=606
            )
            hint_tm = parse_window_title_hint(f"agy [#{cid_tm[:8]}]")
            assert hint_tm is not None
            hit_tm, stale_tm = _lookup_in_registry_detailed(
                hint_tm, [rt], home, proc, follow_live_agy_pid=True
            )
            self.assertIsNone(hit_tm)
            self.assertTrue(stale_tm)

            # 8. Dead agy PID (exited to empty shell) -> resolve_session returns None
            cid_dead = "aaaa9999-0000-4000-8000-000000000099"
            _lock_dead, tp_dead = _write_agy_session(home, cid_dead, str(proj), "dead", create_lock=False)
            pts_dead = root / "pts_dead"
            pts_dead.write_text("", encoding="utf-8")
            write_session_registry_entry(
                rt, cli="agy", session_id=cid_dead, jsonl_path=str(tp_dead), cwd=str(proj), tty=str(pts_dead), agent_pid=99999
            )
            tracker_empty = SessionTracker(
                home_dir=home, runtime_dir=rt, proc_root=proc, tmux_probe_fn=lambda: TmuxServerSnapshot()
            )
            self.assertIsNone(tracker_empty.resolve_session(f"agy · ~/repo [#{cid_dead[:8]}]"))

    def test_bg_tmux_pane_agy_resume_never_hijacks_focused_pane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            proj = root / "repo"
            for d in (home, rt, proj, proc):
                d.mkdir(parents=True)

            pts0, pts1 = root / "pts_0", root / "pts_1"
            for p, mt in ((pts0, 5000.0), (pts1, 4000.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            cid_a = "aaaa1111-0000-4000-8000-000000000001"
            cid_b = "bbbb2222-0000-4000-8000-000000000002"
            cx_focus = "0196ffff-0000-7000-8000-000000000003"
            _lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "bg A", create_lock=False)
            lock_b, _ = _write_agy_session(home, cid_b, str(proj), "bg B", create_lock=True)
            f_cx_focus = _write_codex_rollout(home, cx_focus, str(proj), "focus pane codex", mtime=5000.0)

            _write_fake_proc(proc, 400, comm="tmux", ppid=1, cwd=str(proj))
            _write_fake_proc(proc, 500, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts0)})
            _write_fake_proc(
                proc, 501, comm="codex", ppid=500, cwd=str(proj), cmdline=["codex"], fds={"0": str(pts0), "3": str(f_cx_focus)}
            )
            _write_fake_proc(proc, 600, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts1)})
            _write_fake_proc(
                proc, 601, comm="agy", ppid=600, cwd=str(proj), cmdline=["agy"], fds={"0": str(pts1), "3": str(lock_b)}
            )

            # Background pane %1 had registered agy A; pane_title was cleared while outer title still shows [#aaaa1111]
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tmux_pane="%1",
                tmux_socket="/tmp/tm.sock",
                tty=str(pts1),
                agent_pid=601,
            )

            def fake_probe() -> TmuxServerSnapshot:
                return TmuxServerSnapshot(
                    clients=(TmuxClientInfo("$0", "@0", "%0", 6000.0, "/dev/pts/901", 400, True, "/tmp/tm.sock"),),
                    panes=(
                        TmuxPaneInfo("%0", "$0", "@0", True, True, 500, str(pts0), "/tmp/tm.sock", str(proj), "bash"),
                        TmuxPaneInfo("%1", "$0", "@0", True, False, 600, str(pts1), "/tmp/tm.sock", str(proj), "bash"),
                    ),
                )

            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=proc, tmux_probe_fn=fake_probe)
            hit = tracker.resolve_session(f"agy · ~/repo [#{cid_a[:8]}]")
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual((hit.cli, hit.session_id, hit.matched_by), ("codex", cx_focus, "tmux_proc_scan"))

    def test_multi_runtime_dir_dead_pid_never_overrides_live_agy_unresolved_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc, proj = root / "home", root / "proc", root / "repo"
            xdg_base, cache_base = root / "xdg", root / "cache"
            for d in (home, proc, proj, xdg_base, cache_base):
                d.mkdir(parents=True)

            rt1 = xdg_base / "agent-voice-input"
            rt2 = cache_base / "agent-voice-input"
            pts_live_0 = root / "pts_live_0"
            pts_live_2 = root / "pts_live_2"
            pts_reused = root / "pts_reused"
            pts_bg_tm = root / "pts_bg_tm"
            for p, mt in (
                (pts_live_0, 2000.0),
                (pts_live_2, 2100.0),
                (pts_reused, 8000.0),
                (pts_bg_tm, 9000.0),
            ):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            # Unrelated Claude occupying pts_reused + active background tmux running Codex
            cl_reused = "99998888-7777-4666-8555-444433332222"
            f_cl_reused = _write_claude_jsonl(home, cl_reused, str(proj), "占旧TTY的无关Claude", mtime=8000.0)
            _write_fake_proc(
                proc,
                801,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude"],
                fds={"0": str(pts_reused), "3": str(f_cl_reused)},
            )
            cx_bg = "0196dddd-5555-7000-8000-555555555555"
            f_cx_bg = _write_codex_rollout(home, cx_bg, str(proj), "后台tmux Codex", mtime=9000.0)
            _write_fake_proc(proc, 410, comm="tmux", ppid=1, cwd=str(proj))
            _write_fake_proc(proc, 710, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts_bg_tm)})
            _write_fake_proc(
                proc,
                711,
                comm="codex",
                ppid=710,
                cwd=str(proj),
                cmdline=["codex"],
                fds={"0": str(pts_bg_tm), "3": str(f_cx_bg)},
            )

            # Case 1: rt1 has live PID 605 holding 0 locks; rt2 has dead PID 99991 for same short tag
            cid_zero = "8888bbbb-1111-4888-8888-888888888881"
            _l_z, tp_z = _write_agy_session(home, cid_zero, str(proj), "zero", create_lock=False)
            _write_fake_proc(
                proc, 605, comm="agy", ppid=1, cwd=str(proj), cmdline=["agy"], fds={"0": str(pts_live_0)}
            )
            write_session_registry_entry(
                rt1, cli="agy", session_id=cid_zero, jsonl_path=str(tp_z), cwd=str(proj), tty=str(pts_live_0), agent_pid=605
            )
            write_session_registry_entry(
                rt2, cli="agy", session_id=cid_zero, jsonl_path=str(tp_z), cwd=str(proj), tty=str(pts_reused), agent_pid=99991
            )

            # Case 2: rt1 has dead PID 99992; rt2 has live PID 604 holding 2 root locks (reverse dir order)
            cid_two = "5555eeee-2222-4555-8555-555555555552"
            cid_b1 = "6666ffff-2222-4666-8666-666666666661"
            cid_b2 = "7777aaaa-2222-4777-8777-777777777772"
            _l_t, tp_t = _write_agy_session(home, cid_two, str(proj), "two", create_lock=False)
            lock_b1, _ = _write_agy_session(home, cid_b1, str(proj), "b1", create_lock=True)
            lock_b2, _ = _write_agy_session(home, cid_b2, str(proj), "b2", create_lock=True)
            _write_fake_proc(
                proc,
                604,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_live_2), "3": str(lock_b1), "4": str(lock_b2)},
            )
            write_session_registry_entry(
                rt1, cli="agy", session_id=cid_two, jsonl_path=str(tp_t), cwd=str(proj), tty=str(pts_reused), agent_pid=99992
            )
            write_session_registry_entry(
                rt2, cli="agy", session_id=cid_two, jsonl_path=str(tp_t), cwd=str(proj), tty=str(pts_live_2), agent_pid=604
            )

            bg_snap = TmuxServerSnapshot(
                clients=(TmuxClientInfo("$0", "@0", "%0", 9000.0, "/dev/pts/901", 410, True, "/tmp/bg3.sock"),),
                panes=(
                    TmuxPaneInfo("%0", "$0", "@0", True, True, 710, str(pts_bg_tm), "/tmp/bg3.sock", str(proj), "codex"),
                ),
            )
            env = {
                "HOME": str(home),
                "XDG_RUNTIME_DIR": str(xdg_base),
                "XDG_CACHE_HOME": str(cache_base),
            }
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=None,
                env=env,
                proc_root=proc,
                tmux_probe_fn=lambda: bg_snap,
            )
            # Dead PID in sibling runtime dir MUST NOT override unresolved live agy rejection!
            self.assertIsNone(tracker.resolve_session(f"agy · ~/repo [#{cid_zero[:8]}]"))
            self.assertIsNone(tracker.resolve_session(f"agy · ~/repo [#{cid_two[:8]}]"))


class FullUuidStaleRegistryGapBTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        orig_run = subprocess.run

        def _block_host_ps(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if cmd and Path(str(cmd[0])).name == "ps":
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            return orig_run(cmd, *args, **kwargs)

        for p in (
            mock.patch("agent_voice_input.session_discovery.subprocess.run", side_effect=_block_host_ps),
            mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)
    def test_linux_no_tty_full_uuid_live_recovery_agy_codex_claude_and_anti_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            proj = root / "repo"
            for d in (home, rt, proj, proc):
                d.mkdir(parents=True)

            pts_old = root / "pts_2"
            pts_new = root / "pts_8"
            for p, mt in ((pts_old, 1000.0), (pts_new, 5000.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            # Unrelated Claude running on REUSED old TTY pts_2 (must NOT hijack recovered UUID!)
            cl_other = "99999999-9999-4999-8999-999999999999"
            f_cl_other = _write_claude_jsonl(home, cl_other, str(proj), "无关标签Claude", mtime=6000.0)
            _write_fake_proc(
                proc,
                901,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude"],
                fds={"0": str(pts_old), "3": str(f_cl_other)},
            )

            # 1. agy full UUID: stale registry has dead PID 111 & old tty pts_2; new PID 2000 holds lock on pts_8
            uid_agy = "11112222-3333-4444-8555-666677778888"
            lock_agy, tp_agy = _write_agy_session(home, uid_agy, str(proj), "恢复的agy会话", mtime=4000.0)
            write_session_registry_entry(
                rt, cli="agy", session_id=uid_agy, jsonl_path=str(tp_agy), cwd=str(proj), tty=str(pts_old), agent_pid=111
            )
            _write_fake_proc(
                proc,
                2000,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_new), "3": str(lock_agy)},
            )

            # 2. codex full UUID: stale registry has dead PID 112; new PID 2001 holds rollout FD
            uid_cx = "0196aaaa-1111-7000-8000-111122223333"
            f_cx = _write_codex_rollout(home, uid_cx, str(proj), "恢复的codex会话", mtime=4100.0)
            write_session_registry_entry(
                rt, cli="codex", session_id=uid_cx, jsonl_path=str(f_cx), cwd=str(proj), tty=str(pts_old), agent_pid=112
            )
            _write_fake_proc(
                proc,
                2001,
                comm="codex",
                ppid=1,
                cwd=str(proj),
                cmdline=["codex", "resume", uid_cx],
                fds={"0": str(pts_new), "3": str(f_cx)},
            )

            # 3. claude full UUID via explicit --resume argv (no open JSONL FD!)
            uid_cl_argv = "aaaa2222-3333-4444-8555-666677770001"
            f_cl_argv = _write_claude_jsonl(home, uid_cl_argv, str(proj), "显式resume Claude", mtime=4200.0)
            write_session_registry_entry(
                rt, cli="claude", session_id=uid_cl_argv, jsonl_path=str(f_cl_argv), cwd=str(proj), tty=str(pts_old), agent_pid=113
            )
            _write_fake_proc(
                proc,
                2002,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude", "--resume", uid_cl_argv],
                fds={"0": str(pts_new)},
            )

            # 4. claude full UUID via open root JSONL FD
            uid_cl_fd = "aaaa2222-3333-4444-8555-666677770002"
            f_cl_fd = _write_claude_jsonl(home, uid_cl_fd, str(proj), "持FD的Claude", mtime=4300.0)
            write_session_registry_entry(
                rt, cli="claude", session_id=uid_cl_fd, jsonl_path=str(f_cl_fd), cwd=str(proj), tty=str(pts_old), agent_pid=114
            )
            _write_fake_proc(
                proc,
                2003,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude"],
                fds={"0": str(pts_new), "3": str(f_cl_fd)},
            )

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )

            m_agy = tracker.resolve_session(f"run-agy-yolo --conversation={uid_agy}")
            self.assertIsNotNone(m_agy)
            assert m_agy is not None
            self.assertEqual((m_agy.cli, m_agy.session_id, m_agy.matched_by), ("agy", uid_agy, "title_uuid"))

            m_cx = tracker.resolve_session(f"codex resume {uid_cx}")
            self.assertIsNotNone(m_cx)
            assert m_cx is not None
            self.assertEqual((m_cx.cli, m_cx.session_id, m_cx.matched_by), ("codex", uid_cx, "title_uuid"))

            m_cl_argv = tracker.resolve_session(f"claude --resume {uid_cl_argv}")
            self.assertIsNotNone(m_cl_argv)
            assert m_cl_argv is not None
            self.assertEqual((m_cl_argv.cli, m_cl_argv.session_id, m_cl_argv.matched_by), ("claude", uid_cl_argv, "title_uuid"))

            m_cl_fd = tracker.resolve_session(f"claude · {uid_cl_fd}")
            self.assertIsNotNone(m_cl_fd)
            assert m_cl_fd is not None
            self.assertEqual((m_cl_fd.cli, m_cl_fd.session_id, m_cl_fd.matched_by), ("claude", uid_cl_fd, "title_uuid"))

            # 5. Short tag [#id8] MUST NOT do global recovery even though PID 2000 holds uid_agy!
            #    (With no live process on stale pts_dead, empty shell MUST return None.)
            uid_short = "dddd4444-3333-4444-8555-666677779999"
            lock_short, tp_short = _write_agy_session(home, uid_short, str(proj), "另一标签重开", mtime=4400.0)
            pts_empty = root / "pts_empty"
            pts_empty.write_text("", encoding="utf-8")
            write_session_registry_entry(
                rt, cli="agy", session_id=uid_short, jsonl_path=str(tp_short), cwd=str(proj), tty=str(pts_empty), agent_pid=115
            )
            _write_fake_proc(
                proc,
                2004,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_new), "3": str(lock_short)},
            )
            self.assertIsNone(tracker.resolve_session(f"agy · ~/repo [#{uid_short[:8]}]"))

    def test_dead_cold_disk_claude_mtime_heuristic_fork_and_ssh_veto_strictly_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            proj = root / "repo"
            for d in (home, rt, proj, proc):
                d.mkdir(parents=True)

            pts_empty = root / "pts_empty"
            pts_other = root / "pts_other"
            for p, mt in ((pts_empty, 1000.0), (pts_other, 5000.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            # 1. Dead cold-disk Codex & Claude files (no live process holding them) -> MUST return None
            dead_cx = "0196dead-1111-7000-8000-000000000001"
            f_dead_cx = _write_codex_rollout(home, dead_cx, str(proj), "死盘Codex", mtime=9000.0)
            write_session_registry_entry(
                rt, cli="codex", session_id=dead_cx, jsonl_path=str(f_dead_cx), cwd=str(proj), tty=str(pts_empty), agent_pid=199
            )

            # 2. Unrelated live Claude in SAME proj dir running on the REUSED old TTY (pts_reused!)
            #    while dead_cl has a very fresh mtime -> Gap B 0-hit MUST fail closed immediately
            #    (never fall through to stale_hint_ttys + Claude mtime heuristic to resurrect dead_cl!).
            pts_reused = root / "pts_reused"
            pts_reused.write_text("", encoding="utf-8")
            os.utime(pts_reused, (5500.0, 5500.0))
            dead_cl = "dead2222-2222-4222-8222-222222222222"
            f_dead_cl = _write_claude_jsonl(home, dead_cl, str(proj), "同目录已退出Claude", mtime=9999.0)
            write_session_registry_entry(
                rt, cli="claude", session_id=dead_cl, jsonl_path=str(f_dead_cl), cwd=str(proj), tty=str(pts_reused), agent_pid=198
            )
            _write_fake_proc(
                proc,
                3001,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude"],
                fds={"0": str(pts_reused)},
            )

            # 2b. Ambiguous Gap B: TWO live non-tmux processes matching the same full UUID MUST fail closed!
            dup_cl = "dead4444-4444-4444-8444-444444444444"
            f_dup_cl = _write_claude_jsonl(home, dup_cl, str(proj), "多进程重复UUID", mtime=8000.0)
            write_session_registry_entry(
                rt, cli="claude", session_id=dup_cl, jsonl_path=str(f_dup_cl), cwd=str(proj), tty=str(pts_empty), agent_pid=195
            )
            _write_fake_proc(
                proc,
                3010,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude", "--resume", dup_cl],
                fds={"0": str(pts_other)},
            )
            _write_fake_proc(
                proc,
                3011,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude", "--resume", dup_cl],
                fds={"0": str(pts_other)},
            )

            # 3. Claude launched with --resume <forked_cl> --fork-session -> fork exclusion rule MUST reject!
            forked_cl = "dead3333-3333-4333-8333-333333333333"
            f_forked_cl = _write_claude_jsonl(home, forked_cl, str(proj), "被fork的旧Claude", mtime=9999.0)
            write_session_registry_entry(
                rt, cli="claude", session_id=forked_cl, jsonl_path=str(f_forked_cl), cwd=str(proj), tty=str(pts_empty), agent_pid=197
            )
            _write_fake_proc(
                proc,
                3002,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude", "--resume", forked_cl, "--fork-session"],
                fds={"0": str(pts_other), "3": str(f_forked_cl)},
            )

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            self.assertIsNone(tracker.resolve_session(f"codex resume {dead_cx}"))
            self.assertIsNone(tracker.resolve_session(f"claude --resume {dead_cl}"))
            self.assertIsNone(tracker.resolve_session(f"claude --resume {dup_cl}"))
            self.assertIsNone(tracker.resolve_session(f"claude --resume {forked_cl}"))

            # 4. SSH focused window (window_pid=5000 has foreground ssh child 5001) MUST veto even if
            #    a local live agy process holds the exact UUID!
            uid_live = "55556666-7777-4888-8999-000011112222"
            lock_live, tp_live = _write_agy_session(home, uid_live, str(proj), "本地活agy", mtime=6000.0)
            write_session_registry_entry(
                rt, cli="agy", session_id=uid_live, jsonl_path=str(tp_live), cwd=str(proj), tty=str(pts_empty), agent_pid=196
            )
            _write_fake_proc(
                proc,
                3003,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_other), "3": str(lock_live)},
            )
            _write_fake_proc(proc, 5000, comm="alacritty", ppid=1, cwd=str(proj), cmdline=["alacritty"])
            _write_fake_proc(
                proc,
                5001,
                comm="ssh",
                ppid=5000,
                pgrp=5001,
                tpgid=5001,
                cwd=str(proj),
                cmdline=["ssh", "remote-dev"],
            )
            self.assertIsNone(
                tracker.resolve_session(f"run-agy-yolo --conversation={uid_live}", window_pid=5000)
            )
            self.assertTrue(tracker.last_sync_remote_vetoed)
            # Strict scope (allow_unscoped_fallback=False) with foreground SSH child MUST also refuse Gap B.
            self.assertIsNone(
                tracker.resolve_session(
                    f"run-agy-yolo --conversation={uid_live}",
                    window_pid=5000,
                    allow_unscoped_fallback=False,
                )
            )

            # 5. Bound tmux window MUST NOT bypass tmux via Gap B even when a non-tmux live agy holds uid_live!
            cx_pane = "0196eeee-9999-7000-8000-999988887777"
            f_cx_pane = _write_codex_rollout(home, cx_pane, str(proj), "tmux窗格Codex", mtime=7000.0)
            pts_tm = root / "pts_tm"
            pts_tm.write_text("", encoding="utf-8")
            _write_fake_proc(proc, 4000, comm="tmux", ppid=1, cwd=str(proj))
            _write_fake_proc(proc, 4100, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts_tm)})
            _write_fake_proc(
                proc,
                4101,
                comm="codex",
                ppid=4100,
                cwd=str(proj),
                cmdline=["codex"],
                fds={"0": str(pts_tm), "3": str(f_cx_pane)},
            )
            tmux_snap = TmuxServerSnapshot(
                clients=(TmuxClientInfo("$0", "@0", "%0", 12000.0, "/dev/pts/901", 4000, True, "/tmp/tm2.sock"),),
                panes=(
                    TmuxPaneInfo("%0", "$0", "@0", True, True, 4100, str(pts_tm), "/tmp/tm2.sock", str(proj), "bash"),
                ),
            )
            tracker_tm = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: tmux_snap,
            )
            m_tm = tracker_tm.resolve_session(
                f"run-agy-yolo --conversation={uid_live}",
                window_pid=4000,
            )
            self.assertIsNotNone(m_tm)
            assert m_tm is not None
            self.assertEqual((m_tm.cli, m_tm.session_id, m_tm.matched_by), ("codex", cx_pane, "tmux_proc_scan"))

    def test_gap_b_zero_hit_with_active_tmux_skips_non_tmux_competition_and_tier3_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            proj = root / "repo"
            for d in (home, rt, proj, proc):
                d.mkdir(parents=True)

            pts_dead = root / "pts_dead"
            pts_newer_cl = root / "pts_newer_cl"
            pts_tm = root / "pts_tm"
            for p, mt in ((pts_dead, 1000.0), (pts_newer_cl, 8000.0), (pts_tm, 5000.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            # Dead full-UUID Claude session on disk with fresh mtime=8000.0 (>> tmux client_activity=5000.0).
            dead_cl = "dead7777-7777-4777-8777-777777777777"
            f_dead_cl = _write_claude_jsonl(home, dead_cl, str(proj), "已退出Claude", mtime=8000.0)
            write_session_registry_entry(
                rt,
                cli="claude",
                session_id=dead_cl,
                jsonl_path=str(f_dead_cl),
                cwd=str(proj),
                tty=str(pts_dead),
                agent_pid=191,
            )

            # Unrelated plain non-tmux Claude in the SAME project dir with newer pts_mtime (8000 >= 5000 + 2).
            # Without stale_full_uuid_tmux_only, _resolve_active_tmux_phase would run an unscoped
            # non-tmux scan with Claude mtime heuristic enabled and resurrect dead_cl!
            _write_fake_proc(
                proc,
                3100,
                comm="claude",
                ppid=1,
                cwd=str(proj),
                cmdline=["claude"],
                fds={"0": str(pts_newer_cl)},
            )

            # Active tmux client (activity=5000.0) with focused pane %0 running Codex.
            cx_pane = "0196f000-8888-7000-8000-888888888888"
            f_cx_pane = _write_codex_rollout(home, cx_pane, str(proj), "焦点pane Codex", mtime=5000.0)
            _write_fake_proc(proc, 4000, comm="tmux", ppid=1, cwd=str(proj))
            _write_fake_proc(proc, 4100, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts_tm)})
            _write_fake_proc(
                proc,
                4101,
                comm="codex",
                ppid=4100,
                cwd=str(proj),
                cmdline=["codex"],
                fds={"0": str(pts_tm), "3": str(f_cx_pane)},
            )

            snap_box: list[TmuxServerSnapshot] = [
                TmuxServerSnapshot(
                    clients=(TmuxClientInfo("$0", "@0", "%0", 5000.0, "/dev/pts/901", 4000, True, "/tmp/tm3.sock"),),
                    panes=(
                        TmuxPaneInfo("%0", "$0", "@0", True, True, 4100, str(pts_tm), "/tmp/tm3.sock", str(proj), "bash"),
                    ),
                )
            ]
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: snap_box[0],
            )

            # 1. Focused pane has live Codex -> resolves to focused pane Codex, never resurrects dead_cl!
            m_pane = tracker.resolve_session(f"claude --resume {dead_cl}")
            self.assertIsNotNone(m_pane)
            assert m_pane is not None
            self.assertEqual((m_pane.cli, m_pane.session_id, m_pane.matched_by), ("codex", cx_pane, "tmux_proc_scan"))

            # 2. Focused pane has NO CLI (plain bash) -> returns None (no resurrection, no Tier 3 fallback).
            pts_empty_tm = root / "pts_empty_tm"
            pts_empty_tm.write_text("", encoding="utf-8")
            os.utime(pts_empty_tm, (5000.0, 5000.0))
            _write_fake_proc(proc, 4200, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts_empty_tm)})
            snap_box[0] = TmuxServerSnapshot(
                clients=(TmuxClientInfo("$0", "@0", "%1", 5000.0, "/dev/pts/901", 4000, True, "/tmp/tm3.sock"),),
                panes=(
                    TmuxPaneInfo("%1", "$0", "@0", True, True, 4200, str(pts_empty_tm), "/tmp/tm3.sock", str(proj), "bash"),
                ),
            )
            self.assertIsNone(tracker.resolve_session(f"claude --resume {dead_cl}"))
            self.assertFalse(tracker.last_sync_remote_vetoed)

            # 3. Focused pane runs foreground ssh -> pane SSH veto preserved!
            _write_fake_proc(
                proc,
                4201,
                comm="ssh",
                ppid=4200,
                pgrp=4201,
                tpgid=4201,
                cwd=str(proj),
                cmdline=["ssh", "unlisted-host"],
                fds={"0": str(pts_empty_tm)},
            )
            self.assertIsNone(tracker.resolve_session(f"claude --resume {dead_cl}"))
            self.assertTrue(tracker.last_sync_remote_vetoed)

            # 4. Focused pane has a plain Claude in the SAME dir (no UUID arg, no target FD)
            #    while dead_cl transcript mtime=8000.0 is newer than Claude process start (~1001.0):
            #    stale_full_uuid_tmux_only MUST pass allow_claude_mtime_heuristic=False into pane
            #    scan and return None (never resurrect dead_cl via mtime heuristic).
            (proc / "stat").write_text("btime 1000\n", encoding="utf-8")
            pts_plain_cl = root / "pts_plain_cl"
            pts_plain_cl.write_text("", encoding="utf-8")
            os.utime(pts_plain_cl, (5000.0, 5000.0))
            _write_fake_proc(proc, 4300, comm="bash", ppid=1, cwd=str(proj), fds={"0": str(pts_plain_cl)})
            _write_fake_proc(
                proc,
                4301,
                comm="claude",
                ppid=4300,
                cwd=str(proj),
                cmdline=["claude"],
                fds={"0": str(pts_plain_cl)},
            )
            snap_box[0] = TmuxServerSnapshot(
                clients=(TmuxClientInfo("$0", "@0", "%2", 5000.0, "/dev/pts/901", 4000, True, "/tmp/tm3.sock"),),
                panes=(
                    TmuxPaneInfo("%2", "$0", "@0", True, True, 4300, str(pts_plain_cl), "/tmp/tm3.sock", str(proj), "bash"),
                ),
            )
            self.assertIsNone(tracker.resolve_session(f"claude --resume {dead_cl}"))
            self.assertFalse(tracker.last_sync_remote_vetoed)

            # 5. Focused pane Claude with explicit --session-id or open FD still resolves cleanly.
            live_cl = "11112222-3333-4444-8555-666677778888"
            f_live_cl = _write_claude_jsonl(home, live_cl, str(proj), "焦点pane活Claude", mtime=5000.0)
            _write_fake_proc(
                proc,
                4301,
                comm="claude",
                ppid=4300,
                cwd=str(proj),
                cmdline=["claude", "--session-id", live_cl],
                fds={"0": str(pts_plain_cl), "3": str(f_live_cl)},
            )
            m_cl_pane = tracker.resolve_session(f"claude --resume {dead_cl}")
            self.assertIsNotNone(m_cl_pane)
            assert m_cl_pane is not None
            self.assertEqual((m_cl_pane.cli, m_cl_pane.session_id, m_cl_pane.matched_by), ("claude", live_cl, "tmux_proc_scan"))

            # 6. Non-empty tmux clients but unresolvable active_target -> outer stale_full_uuid_tmux_only
            #    guard returns None directly without falling into Tier 3 non-tmux fallback.
            snap_box[0] = TmuxServerSnapshot(
                clients=(TmuxClientInfo("$0", "@0", "%99", 5000.0, "/dev/pts/901", 4000, True, "/tmp/tm3.sock"),),
                panes=(),
            )
            self.assertIsNone(tracker.resolve_session(f"claude --resume {dead_cl}"))


def _make_snapshot(match: SessionMatch) -> SessionSnapshot:
    return SessionSnapshot(
        match=match,
        generation=1,
        clean_turns=[],
        git_status="",
        hotwords=[],
        byte_offset=0,
    )


class DiagMatchedByTests(unittest.TestCase):
    def test_build_pipeline_summary_records_and_sanitizes_matched_by(self) -> None:
        # 1. Valid known matched_by preserved
        snap_ok = _make_snapshot(
            SessionMatch(
                cli="agy",
                session_id="aaaa1111-1111-4111-8111-111111111111",
                jsonl_path="/tmp/t.jsonl",
                cwd="/tmp/repo",
                matched_by="title_uuid",
            )
        )
        s_ok = build_pipeline_summary(1, PipelineResult(ok=True, seq_id=1, session=snap_ok))
        self.assertEqual(s_ok["matched_by"], "title_uuid")

        # 2. No session -> empty string
        s_none = build_pipeline_summary(2, PipelineResult(ok=True, seq_id=2, session=None))
        self.assertEqual(s_none["matched_by"], "")

        # 3. Untrusted local matched_by -> "other"
        snap_bad_local = _make_snapshot(
            SessionMatch(
                cli="codex",
                session_id="bbbb2222-2222-4222-8222-222222222222",
                jsonl_path="/tmp/t.jsonl",
                cwd="/tmp/repo",
                matched_by="/Users/secret/private/path",
            )
        )
        s_bad_local = build_pipeline_summary(3, PipelineResult(ok=True, seq_id=3, session=snap_bad_local))
        self.assertEqual(s_bad_local["matched_by"], "other")

        # 4. Untrusted remote matched_by -> "remote"
        snap_bad_remote = _make_snapshot(
            SessionMatch(
                cli="codex",
                session_id="cccc3333-3333-4333-8333-333333333333",
                jsonl_path="/tmp/t.jsonl",
                cwd="/tmp/repo",
                matched_by="evil\ninjection /etc/passwd",
                origin="remote",
                host_name="devbox",
            )
        )
        s_bad_remote = build_pipeline_summary(4, PipelineResult(ok=True, seq_id=4, session=snap_bad_remote))
        self.assertEqual(s_bad_remote["matched_by"], "remote")

    def test_diagnose_sanitizes_matched_by_in_records_and_live_session_snapshot(self) -> None:
        # 1. Closed KNOWN_MATCHED_BY allowlist (30 values incl. GROKBOT_MATCHED_BY="grokbot_selection")
        #    plus "other" and "" pass cleanly in historical diag records.
        self.assertEqual(GROKBOT_MATCHED_BY, "grokbot_selection")
        self.assertIn(GROKBOT_MATCHED_BY, KNOWN_MATCHED_BY)
        for val in (*sorted(KNOWN_MATCHED_BY), "other", ""):
            cleaned = diag_mod._sanitize_diag_record({"seq_id": 1, "matched_by": val}, redact_secrets)
            self.assertEqual(cleaned["matched_by"], val, f"failed for {val!r}")

        # 2. Unknown free identifiers (even lowercase snake_case like private_client_name or
        #    non-allowlisted grokbot_desktop) plus injected/path/overlong strings are cleared to ""!
        for bad in (
            "private_client_name",
            "grokbot_desktop",
            "/Users/alice/secret",
            "remote_ssh; rm -rf /",
            "Title_UUID",
            "user spoken prose here",
            "a" * 41,
            "foo\nbar",
        ):
            cleaned = diag_mod._sanitize_diag_record({"seq_id": 1, "matched_by": bad}, redact_secrets)
            self.assertEqual(cleaned["matched_by"], "", f"expected empty for {bad!r}")

        # 3. End-to-end append_diag_record -> collect_live_diagnostics preserves matched_by
        #    and stays backward-compatible with legacy records omitting matched_by, while also
        #    sanitizing snap.match.matched_by against the closed allowlist (both remote and local).
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(parents=True)
            append_diag_record(rt, {"seq_id": 1, "ok": True, "matched_by": "tty_ps", "total_ms": 120})
            append_diag_record(rt, {"seq_id": 2, "ok": True, "total_ms": 150})  # legacy without matched_by
            append_diag_record(rt, {"seq_id": 3, "ok": True, "matched_by": "private_client_name", "total_ms": 180})

            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": str(Path(td) / "avi_home")}
            cfg = Config()

            remote_bad_snap = _make_snapshot(
                SessionMatch(
                    cli="codex",
                    session_id="aaaa1111-1111-4111-8111-111111111111",
                    jsonl_path="",
                    cwd="/remote/repo",
                    matched_by="private_client_name",
                    origin="remote",
                    host_name="gpu-box",
                )
            )
            with (
                mock.patch.object(diag_mod, "probe_daemon_status", return_value={"ok": False}),
                mock.patch.object(diag_mod.SessionTracker, "sync_session", return_value=remote_bad_snap),
            ):
                payload = diag_mod.collect_live_diagnostics(
                    cfg, env, runtime_dir=rt, last=10, window_title="test"
                )
            recs = payload["recent_results"]
            self.assertEqual(len(recs), 3)
            self.assertEqual(recs[0]["matched_by"], "tty_ps")
            self.assertNotIn("matched_by", recs[1])
            self.assertEqual(recs[2]["matched_by"], "")
            self.assertEqual(payload["session_match"]["matched_by"], "remote")

            # Local unknown free identifier collapses to "other" and true allowlisted value passes through
            local_bad_snap = _make_snapshot(
                SessionMatch(
                    cli="agy",
                    session_id="bbbb2222-2222-4222-8222-222222222222",
                    jsonl_path="",
                    cwd="/tmp/repo",
                    matched_by="private_client_name",
                )
            )
            with (
                mock.patch.object(diag_mod, "probe_daemon_status", return_value={"ok": False}),
                mock.patch.object(diag_mod.SessionTracker, "sync_session", return_value=local_bad_snap),
            ):
                payload_l = diag_mod.collect_live_diagnostics(
                    cfg, env, runtime_dir=rt, last=10, window_title="test"
                )
            self.assertEqual(payload_l["session_match"]["matched_by"], "other")

            valid_snap = _make_snapshot(
                SessionMatch(
                    cli="grokbot",
                    session_id="cccc3333-3333-4333-8333-333333333333",
                    jsonl_path="",
                    cwd="/tmp/repo",
                    matched_by=GROKBOT_MATCHED_BY,
                )
            )
            with (
                mock.patch.object(diag_mod, "probe_daemon_status", return_value={"ok": False}),
                mock.patch.object(diag_mod.SessionTracker, "sync_session", return_value=valid_snap),
            ):
                payload_v = diag_mod.collect_live_diagnostics(
                    cfg, env, runtime_dir=rt, last=10, window_title="test"
                )
            self.assertEqual(payload_v["session_match"]["matched_by"], GROKBOT_MATCHED_BY)


if __name__ == "__main__":
    unittest.main()
