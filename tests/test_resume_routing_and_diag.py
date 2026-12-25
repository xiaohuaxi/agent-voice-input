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
from agent_voice_input.session_model import (  # noqa: E402
    SessionSnapshot,
    TitleHint,
    parse_window_title_hint,
)
from agent_voice_input.session_registry import (  # noqa: E402
    EMPTY_REGISTRY_VERDICT,
    RegistryVerdict,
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
            mock.patch.object(sctx._os_compat, "is_wsl_or_posix_host", return_value=True),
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
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if p == pid_p else "dead"
                ),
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
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if p == pid_p else "dead"
                ),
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
            self.assertEqual(Path(cwd_ok), proj)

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
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if p == pid_p else "dead"
                ),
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
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if p == pid_p else "dead"
                ),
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
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda p: p == pid_p),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if p == pid_p else "dead"
                ),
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

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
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

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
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
            hit_sub, verdict_sub = _lookup_in_registry_detailed(hint_sub, [rt], home, proc)
            self.assertIsNone(hit_sub)
            self.assertFalse(verdict_sub.stale_exited)
            self.assertTrue(verdict_sub.agy_reg_rejected)
            self.assertTrue(verdict_sub.blocks_agy_global_lock_fallback)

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
                hit_wsl, verdict_wsl = _lookup_in_registry_detailed(hint_wsl, [rt], home, proc)
            self.assertIsNone(hit_wsl)
            self.assertFalse(verdict_wsl.stale_exited)
            self.assertTrue(verdict_wsl.agy_reg_rejected)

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
            hit_u, verdict_u = _lookup_in_registry_detailed(hint_unobs, [rt], home, proc)
            self.assertIsNone(hit_u)
            self.assertFalse(verdict_u.stale_exited)
            self.assertTrue(verdict_u.agy_owner_unverified)
            self.assertTrue(verdict_u.agy_reg_rejected)

            # 4. Corrupted JSON registry file -> neither hit nor stale_exited
            cid_bad = "4444dddd-4444-4444-8444-444444444444"
            (sdir / f"agy-{cid_bad[:8]}.json").write_text("{corrupt", encoding="utf-8")
            hint_bad = parse_window_title_hint(f"agy [#{cid_bad[:8]}]")
            assert hint_bad is not None
            hit_bad, verdict_bad = _lookup_in_registry_detailed(hint_bad, [rt], home, proc)
            self.assertIsNone(hit_bad)
            self.assertEqual(verdict_bad, EMPTY_REGISTRY_VERDICT)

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
            hit_amb, verdict_amb = _lookup_in_registry_detailed(
                hint_amb,
                [rt],
                home,
                proc,
                follow_live_agy_pid=True,
            )
            self.assertIsNone(hit_amb)
            self.assertFalse(verdict_amb.stale_exited)
            self.assertTrue(verdict_amb.agy_switch_unresolved)
            self.assertTrue(verdict_amb.agy_lock_released)
            self.assertTrue(verdict_amb.agy_reg_rejected)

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
            hit_z, verdict_z = _lookup_in_registry_detailed(
                hint_z,
                [rt],
                home,
                proc,
                follow_live_agy_pid=True,
            )
            self.assertIsNone(hit_z)
            self.assertFalse(verdict_z.stale_exited)
            self.assertTrue(verdict_z.agy_switch_unresolved)
            self.assertTrue(verdict_z.agy_lock_released)
            self.assertTrue(verdict_z.agy_reg_rejected)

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
            hit_tm, verdict_tm = _lookup_in_registry_detailed(
                hint_tm, [rt], home, proc, follow_live_agy_pid=True
            )
            self.assertIsNone(hit_tm)
            self.assertTrue(verdict_tm.stale_exited)
            self.assertTrue(verdict_tm.agy_lock_released)
            self.assertTrue(verdict_tm.agy_reg_rejected)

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

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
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

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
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
            mock.patch.object(sctx._os_compat, "is_wsl_or_posix_host", return_value=True),
        ):
            p.start()
            self.addCleanup(p.stop)
    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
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

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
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

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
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

            env = {
                "HOME": td,
                "USERPROFILE": td,
                "AGENT_VOICE_INPUT_HOME": str(Path(td) / "avi_home"),
            }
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


class LocalAgyNarrowGapsA2Tests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        orig_run = subprocess.run

        def _block_host_ps(cmd: object, *args: object, **kwargs: object) -> object:
            if isinstance(cmd, (list, tuple)) and cmd and Path(str(cmd[0])).name == "ps":
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            return orig_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

        for p in (
            mock.patch("agent_voice_input.session_discovery.subprocess.run", side_effect=_block_host_ps),
            mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
            mock.patch.object(sctx._os_compat, "is_wsl_or_posix_host", return_value=True),
        ):
            p.start()
            self.addCleanup(p.stop)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_plain_tty_agy_negative_evidence_blocks_global_lock_fallback_and_preserves_unhooked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            proj = root / "repo"
            for d in (home, rt, proj, proc):
                d.mkdir(parents=True)

            pts_p = root / "pts_p"
            pts_p_unver = root / "pts_p_unver"
            pts_q = root / "pts_q"
            pts_unhooked = root / "pts_unhooked"
            for p, mt in (
                (pts_p, 2000.0),
                (pts_p_unver, 2100.0),
                (pts_q, 2200.0),
                (pts_unhooked, 2300.0),
            ):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            cid_a = "aaaa1111-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            cid_u = "cccc3333-3333-4333-8333-333333333333"
            lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "窗口Q活跃会话A", mtime=3000.0)
            lock_b, tp_b = _write_agy_session(home, cid_b, str(proj), "窗口P新会话B", mtime=3100.0)
            lock_u, tp_u = _write_agy_session(home, cid_u, str(proj), "不可核实会话U", mtime=3200.0)

            # Window Q (PID 602 on pts_q, same repo dir) actively holds lock A.
            _write_fake_proc(
                proc,
                602,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_q), "3": str(lock_a)},
            )
            # Window P (PID 601 on pts_p, same repo dir) released lock A and holds 0 locks.
            _write_fake_proc(
                proc,
                601,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_p)},
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_p),
                agent_pid=601,
            )

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )

            # 1a. lock_released on plain TTY: _lookup_tty_in_registry propagates negative evidence,
            #     blocking _find_storage_session_for_cli global presence/*.lock fallback to Q's A!
            reg_hit, reg_verdict = sreg._lookup_tty_in_registry(
                str(pts_p),
                {601},
                {"agy"},
                [rt],
                home,
                proc,
                fallback_cwd=str(proj),
            )
            self.assertIsNone(reg_hit)
            self.assertEqual(reg_verdict, RegistryVerdict(agy_lock_released=True))
            self.assertTrue(reg_verdict.blocks_agy_global_lock_fallback)
            self.assertIsNone(
                tracker.resolve_session("agy · ~/repo", window_tty=str(pts_p), window_cwd=str(proj))
            )
            self.assertIsNone(
                tracker.resolve_session(
                    f"agy · ~/repo [#{cid_a[:8]}]",
                    window_tty=str(pts_p),
                    window_cwd=str(proj),
                )
            )

            # 1b. owner_unverified on plain TTY (unreadable /proc/<pid>/fd): also blocks global fallback!
            _write_fake_proc(
                proc,
                603,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_p_unver)},
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_u,
                jsonl_path=str(tp_u),
                cwd=str(proj),
                tty=str(pts_p_unver),
                agent_pid=603,
            )
            unver_fd_dir = proc / "603" / "fd"
            orig_listdir = os.listdir

            def _deny_603_fd(path: object = ".") -> list[str]:
                if Path(os.fspath(path)) == unver_fd_dir:  # type: ignore[arg-type]
                    raise PermissionError("EACCES")
                return orig_listdir(path)  # type: ignore[arg-type]

            with mock.patch("agent_voice_input.session_discovery.os.listdir", side_effect=_deny_603_fd):
                hit_u, verdict_u = sreg._lookup_tty_in_registry(
                    str(pts_p_unver),
                    {603},
                    {"agy"},
                    [rt],
                    home,
                    proc,
                    fallback_cwd=str(proj),
                )
                self.assertIsNone(hit_u)
                self.assertEqual(verdict_u, RegistryVerdict(agy_owner_unverified=True))
                self.assertTrue(verdict_u.blocks_agy_global_lock_fallback)
                self.assertIsNone(
                    tracker.resolve_session(
                        "agy · ~/repo", window_tty=str(pts_p_unver), window_cwd=str(proj)
                    )
                )

            # 1c. When P released A and now holds its OWN lock B, per-PID FD match still resolves B!
            os.symlink(str(lock_b), proc / "601" / "fd" / "3")
            hit_sw = tracker.resolve_session(
                "agy · ~/repo", window_tty=str(pts_p), window_cwd=str(proj)
            )
            self.assertIsNotNone(hit_sw)
            assert hit_sw is not None
            self.assertEqual((hit_sw.cli, hit_sw.session_id, hit_sw.matched_by), ("agy", cid_b, "tty_ps"))

            # 1d. Valid registry hit for B on same TTY supersedes older released record A
            #     and must return an empty RegistryVerdict.
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_b,
                jsonl_path=str(tp_b),
                cwd=str(proj),
                tty=str(pts_p),
                agent_pid=601,
            )
            hit_both, verdict_both = sreg._lookup_tty_in_registry(
                str(pts_p),
                {601},
                {"agy"},
                [rt],
                home,
                proc,
                fallback_cwd=str(proj),
            )
            self.assertIsNotNone(hit_both)
            assert hit_both is not None
            self.assertEqual(hit_both.session_id, cid_b)
            self.assertEqual(verdict_both, EMPTY_REGISTRY_VERDICT)
            self.assertFalse(verdict_both.blocks_agy_global_lock_fallback)

            # 1e. Control (unhooked TTY with NO registry record): retains original global fallback.
            _write_fake_proc(
                proc,
                604,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_unhooked)},
            )
            hit_unhooked = tracker.resolve_session(
                "agy · ~/repo", window_tty=str(pts_unhooked), window_cwd=str(proj)
            )
            self.assertIsNotNone(hit_unhooked)
            assert hit_unhooked is not None
            self.assertEqual(
                (hit_unhooked.cli, hit_unhooked.matched_by),
                ("agy", "tty_ps"),
            )
            self.assertIn(hit_unhooked.session_id, {cid_a, cid_b})

    def test_darwin_tmux_agy_lock_released_and_owner_unverified_block_global_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt = root / "home", root / "rt"
            missing_proc = root / "missing_proc"
            proj = root / "repo"
            for d in (home, rt, proj):
                d.mkdir(parents=True)

            cid_a = "aaaa1111-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            _lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "其他窗格活跃A", mtime=4000.0)
            lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj), "当前窗格新会话B", mtime=4100.0)

            pane_tty = "/dev/ttys010"
            tmux_sock = "/tmp/darwin-tm.sock"
            pane_plain = TmuxPaneInfo(
                "%0", "$0", "@0", True, True, 700, pane_tty, tmux_sock, str(proj), "agy"
            )
            pane_tagged = TmuxPaneInfo(
                "%0", "$0", "@0", True, True, 700, pane_tty, tmux_sock, str(proj), f"agy [#{cid_a[:8]}]"
            )
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=missing_proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            tty_rows = (
                {700, 701},
                [(701, "agy")],
                False,
                {701: 0.0},
                {701: ["agy"]},
                [(701, 700, "agy", 0.0, ["agy"])],
            )

            # 1. Stage 1b lock_released (registry bound to tmux_pane="%0", PID 701 observed with 0 locks,
            #    while another window holds lock A globally) -> MUST block global presence/*.lock fallback!
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tmux_pane="%0",
                tmux_socket=tmux_sock,
                tty=pane_tty,
                agent_pid=701,
            )
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows),
                mock.patch.object(sreg, "_is_same_user_pid_alive", return_value=True),
                mock.patch.object(sreg, "_probe_nonproc_cli_pid_state", return_value="alive"),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({}, {701: str(proj)}, {701}),
                ),
            ):
                hit_rel_1b, auth_empty_1b = tracker._resolve_tmux_active_pane_detailed(
                    pane_plain, [rt], window_title="tmux"
                )
            self.assertIsNone(hit_rel_1b)
            self.assertTrue(auth_empty_1b)

            # 2. Stage 1b owner_unverified (lsof cannot observe PID 701 -> observed_pids=set()) -> blocked!
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows),
                mock.patch.object(sreg, "_is_same_user_pid_alive", return_value=True),
                mock.patch.object(sreg, "_probe_nonproc_cli_pid_state", return_value="alive"),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({}, {}, set()),
                ),
            ):
                hit_unv_1b, auth_empty_unv = tracker._resolve_tmux_active_pane_detailed(
                    pane_plain, [rt], window_title="tmux"
                )
            self.assertIsNone(hit_unv_1b)
            self.assertTrue(auth_empty_unv)

            # 3. Stage 1b lock_released when PID 701 actually holds new lock B -> per-PID lsof finds B!
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows),
                mock.patch.object(sreg, "_is_same_user_pid_alive", return_value=True),
                mock.patch.object(sreg, "_probe_nonproc_cli_pid_state", return_value="alive"),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({701: [str(lock_b)]}, {701: str(proj)}, {701}),
                ),
            ):
                hit_sw_1b, auth_empty_sw = tracker._resolve_tmux_active_pane_detailed(
                    pane_plain, [rt], window_title="tmux"
                )
            self.assertIsNotNone(hit_sw_1b)
            assert hit_sw_1b is not None
            self.assertEqual(
                (hit_sw_1b.cli, hit_sw_1b.session_id, hit_sw_1b.matched_by),
                ("agy", cid_b, "tmux_proc_scan"),
            )
            self.assertFalse(auth_empty_sw)

            # 4. Stage 1a lock_released (pane_title carries [#aaaa1111], registry has tmux_pane="") -> blocked!
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=pane_tty,
                agent_pid=701,
            )
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows),
                mock.patch.object(sreg, "_is_same_user_pid_alive", return_value=True),
                mock.patch.object(sreg, "_probe_nonproc_cli_pid_state", return_value="alive"),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({}, {701: str(proj)}, {701}),
                ),
            ):
                hit_rel_1a, auth_empty_1a = tracker._resolve_tmux_active_pane_detailed(
                    pane_tagged, [rt], window_title="tmux"
                )
            self.assertIsNone(hit_rel_1a)
            self.assertTrue(auth_empty_1a)

            # 5. Control: Unhooked Darwin tmux pane (empty runtime dir) retains global lock fallback.
            rt_empty = root / "rt_empty"
            rt_empty.mkdir(parents=True)
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({}, {701: str(proj)}, {701}),
                ),
            ):
                hit_unhooked, auth_empty_u = tracker._resolve_tmux_active_pane_detailed(
                    pane_plain, [rt_empty], window_title="tmux"
                )
            self.assertIsNotNone(hit_unhooked)
            assert hit_unhooked is not None
            self.assertEqual((hit_unhooked.cli, hit_unhooked.matched_by), ("agy", "tmux_proc_scan"))
            self.assertFalse(auth_empty_u)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_short_6_and_7_char_tags_enforce_8_char_registry_owner_and_ambiguity_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, rt2, proc = root / "home", root / "rt", root / "rt2", root / "proc"
            proj = root / "repo"
            for d in (home, rt, rt2, proj, proc):
                d.mkdir(parents=True)

            pts_1 = root / "pts_1"
            pts_2 = root / "pts_2"
            for p, mt in ((pts_1, 3000.0), (pts_2, 3100.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            cid_a = "abcdef01-1111-4111-8111-111111111111"
            cid_b = "abcdef02-2222-4222-8222-222222222222"
            cid_unreg = "fedcba01-3333-4333-8333-333333333333"
            lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "会话A", mtime=4000.0)
            lock_b, tp_b = _write_agy_session(home, cid_b, str(proj), "会话B", mtime=4100.0)
            lock_unreg, _tp_unreg = _write_agy_session(home, cid_unreg, str(proj), "未注册会话", mtime=4200.0)

            _write_fake_proc(
                proc,
                801,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_1), "3": str(lock_a)},
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_1),
                agent_pid=801,
            )
            # Decoy non-hex filename sharing prefix must be ignored by short-prefix scan.
            decoy_reg = rt / "sessions" / "agy-abcdef01-extra.json"
            decoy_reg.write_text(
                json.dumps({"cli": "agy", "session_id": cid_b, "agent_pid": 802, "jsonl_path": str(tp_b)}),
                encoding="utf-8",
            )
            os.chmod(decoy_reg, 0o600)

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )

            # 1. Valid owner: 6-char [#abcdef], 7-char [#abcdef0], and [§abcdef] hit registry cleanly.
            for tag in ("[#abcdef]", "[#abcdef0]", "[§abcdef]", "[§abcdef0]", "[#abcdef01]"):
                hit_ok = tracker.resolve_session(f"agy · ~/repo {tag}", window_tty=str(pts_1))
                self.assertIsNotNone(hit_ok, f"expected hit for {tag}")
                assert hit_ok is not None
                self.assertEqual((hit_ok.cli, hit_ok.session_id, hit_ok.matched_by), ("agy", cid_a, "registry"))

            # 2. Different window TTY (pts_2) MUST NOT hijack pts_1's session via 6/7-char short tag!
            for tag in ("[#abcdef]", "[#abcdef0]"):
                self.assertIsNone(
                    tracker.resolve_session(f"agy · ~/repo {tag}", window_tty=str(pts_2)),
                    f"cross-TTY hijack via {tag}",
                )

            # 3. Dead registered owner PID while ANOTHER process (PID 802 on pts_2) holds lock_a:
            #    6/7-char short tag MUST be intercepted by registry (saw_stale_exited=True), never bypassing!
            _write_fake_proc(
                proc,
                802,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_2), "3": str(lock_a)},
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_1),
                agent_pid=99801,  # dead PID
            )
            (proc / "801" / "fd" / "3").unlink()  # remove old lock link on 801
            # Remove 801 from proc so pts_1 is an empty shell
            for p_item in sorted((proc / "801").rglob("*"), reverse=True):
                if p_item.is_symlink() or p_item.is_file():
                    p_item.unlink()
                else:
                    p_item.rmdir()
            (proc / "801").rmdir()

            for tag in ("[#abcdef]", "[#abcdef0]"):
                hint_dead = parse_window_title_hint(f"agy · ~/repo {tag}")
                assert hint_dead is not None
                hit_d, verdict_d = _lookup_in_registry_detailed(hint_dead, [rt], home, proc)
                self.assertIsNone(hit_d)
                self.assertTrue(verdict_d.stale_exited, f"expected stale_exited for dead owner on {tag}")
                self.assertTrue(verdict_d.agy_reg_rejected)
                self.assertIn(str(pts_1), sreg._collect_stale_registry_ttys(hint_dead, [rt]))
                self.assertIsNone(tracker.resolve_session(f"agy · ~/repo {tag}"))
                self.assertIsNone(tracker.resolve_session(f"agy · ~/repo {tag}", window_tty=str(pts_1)))

            # 4. Live owner PID 801 whose lock is released (0 locks) while PID 802 holds lock_a:
            #    6/7-char short tag MUST fail closed (no bypass to PID 802)!
            _write_fake_proc(
                proc,
                801,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_1)},
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_1),
                agent_pid=801,
            )
            for tag in ("[#abcdef]", "[#abcdef0]"):
                self.assertIsNone(tracker.resolve_session(f"agy · ~/repo {tag}"))
                self.assertIsNone(tracker.resolve_session(f"agy · ~/repo {tag}", window_tty=str(pts_1)))

            # 5. Live owner PID 801 with unreadable /proc/801/fd (owner_unverified) while PID 802 holds lock_a:
            #    6/7-char short tag MUST fail closed!
            fd801 = proc / "801" / "fd"
            orig_listdir = os.listdir

            def _deny_801_fd(path: object = ".") -> list[str]:
                if Path(os.fspath(path)) == fd801:  # type: ignore[arg-type]
                    raise PermissionError("EACCES")
                return orig_listdir(path)  # type: ignore[arg-type]

            with mock.patch("agent_voice_input.session_discovery.os.listdir", side_effect=_deny_801_fd):
                for tag in ("[#abcdef]", "[#abcdef0]"):
                    self.assertIsNone(tracker.resolve_session(f"agy · ~/repo {tag}"))

            # 6. Same (cli, sid) across two runtime dirs (rt1 dead + rt2 live) is NOT ambiguous!
            os.symlink(str(lock_a), proc / "801" / "fd" / "3")
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_1),
                agent_pid=99801,
            )
            write_session_registry_entry(
                rt2,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_1),
                agent_pid=801,
            )
            hint_multi_rt = parse_window_title_hint("agy · ~/repo [#abcdef]")
            assert hint_multi_rt is not None
            hit_multi, verdict_multi = _lookup_in_registry_detailed(
                hint_multi_rt, [rt, rt2], home, proc
            )
            self.assertIsNotNone(hit_multi)
            assert hit_multi is not None
            self.assertEqual(hit_multi.match.session_id, cid_a)
            self.assertFalse(verdict_multi.stale_exited)
            self.assertFalse(verdict_multi.ambiguous)
            self.assertTrue(verdict_multi.agy_reg_rejected)

            # 7. Multi-candidate ambiguity: agy-abcdef01.json + agy-abcdef02.json share 6 & 7 char prefix.
            #    Restore PID 801 on lock_a, put PID 802 on lock_b, register both in rt.
            (proc / "802" / "fd" / "3").unlink()
            os.symlink(str(lock_b), proc / "802" / "fd" / "3")
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_1),
                agent_pid=801,
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_b,
                jsonl_path=str(tp_b),
                cwd=str(proj),
                tty=str(pts_2),
                agent_pid=802,
            )
            for tag in ("[#abcdef]", "[#abcdef0]"):
                hint_amb = parse_window_title_hint(f"agy · ~/repo {tag}")
                assert hint_amb is not None
                hit_amb, verdict_amb = _lookup_in_registry_detailed(hint_amb, [rt], home, proc)
                self.assertIsNone(hit_amb)
                self.assertFalse(verdict_amb.stale_exited)
                self.assertTrue(verdict_amb.ambiguous, f"expected ambiguous verdict for {tag}")
                self.assertTrue(verdict_amb.agy_reg_rejected)
                self.assertIsNone(tracker.resolve_session(f"agy · ~/repo {tag}"))
                self.assertIsNone(tracker.resolve_session(f"agy · ~/repo {tag}", window_tty=str(pts_1)))

            # Even if one of the two colliding sessions is dead, 6/7-char tag stays ambiguous (no hijack)!
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_1),
                agent_pid=99801,
            )
            self.assertIsNone(tracker.resolve_session("agy · ~/repo [#abcdef]"))
            self.assertIsNone(tracker.resolve_session("agy · ~/repo [#abcdef0]"))

            # Full 8-char tags stay unambiguous and resolve exact respective sessions!
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_1),
                agent_pid=801,
            )
            hit_8a = tracker.resolve_session(f"agy · ~/repo [#{cid_a[:8]}]", window_tty=str(pts_1))
            hit_8b = tracker.resolve_session(f"agy · ~/repo [#{cid_b[:8]}]", window_tty=str(pts_2))
            self.assertIsNotNone(hit_8a)
            self.assertIsNotNone(hit_8b)
            assert hit_8a is not None and hit_8b is not None
            self.assertEqual(hit_8a.session_id, cid_a)
            self.assertEqual(hit_8b.session_id, cid_b)

            # Ambiguous 6-char tag in tmux pane_title skips _lookup_by_short_prefix in Stage 1a!
            pane_amb = TmuxPaneInfo(
                "%9", "$0", "@0", True, True, 0, "/dev/pts/999", "/tmp/amb.sock", str(proj), "agy [#abcdef]"
            )
            hit_pane_amb, _ = tracker._resolve_tmux_active_pane_detailed(pane_amb, [rt])
            self.assertIsNone(hit_pane_amb)

            # 8. Illegal / glob-injection / path-traversal tokens are safely rejected before FS scan.
            for bad_tok in ("abcdef*", "abcde?", "abc[de]", "../../et", "abcde", "abcdef-1", "", "abcdef/x"):
                bad_hint = TitleHint(session_token=bad_tok, is_full_uuid=False, cli="agy", explicit_cli=True)
                self.assertEqual(
                    _lookup_in_registry_detailed(bad_hint, [rt], home, proc),
                    (None, EMPTY_REGISTRY_VERDICT),
                )
                self.assertEqual(sreg._collect_stale_registry_ttys(bad_hint, [rt]), set())

            # 9. Control: Unregistered 6-char short tag still resolves via live /proc fallback!
            _write_fake_proc(
                proc,
                803,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_2), "3": str(lock_unreg)},
            )
            hit_unreg = tracker.resolve_session("agy · ~/repo [#fedcba]")
            self.assertIsNotNone(hit_unreg)
            assert hit_unreg is not None
            self.assertEqual(
                (hit_unreg.cli, hit_unreg.session_id, hit_unreg.matched_by),
                ("agy", cid_unreg, "title_prefix"),
            )

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_rejected_agy_registry_blocks_global_lock_fallback_across_tty_darwin_tmux_and_multi_rt(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt1, rt2, proc = root / "rt1", root / "rt2", root / "proc"
            missing_proc = root / "missing_proc"
            proj = root / "repo"
            for d in (home, rt1, rt2, proc, proj):
                d.mkdir(parents=True)

            pts_p = root / "pts_p"
            pts_q = root / "pts_q"
            for p, mt in ((pts_p, 3000.0), (pts_q, 3100.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            cid_a = "abcdef01-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "窗口Q接管的会话A", mtime=4000.0)
            lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj), "窗口P新会话B", mtime=4100.0)
            tags = (f"[#{cid_a[:6]}]", f"[#{cid_a[:7]}]", f"[#{cid_a[:8]}]")

            # Window Q (PID 602 on pts_q) holds lock_a; Window P (PID 601 on pts_p) runs agy in SAME repo
            # with NO lock of its own yet.
            _write_fake_proc(
                proc,
                602,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_q), "3": str(lock_a)},
            )
            _write_fake_proc(
                proc,
                601,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_p)},
            )

            # 1a. Plain TTY: Q took over A and updated registry to pts_q / PID 602.
            #     P keeps A's stale 6/7/8-char title tag while running agy in the same repo with no lock.
            write_session_registry_entry(
                rt1,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_q),
                agent_pid=602,
            )
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt1,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            for tag in tags:
                self.assertIsNone(
                    tracker.resolve_session(
                        f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                    ),
                    f"plain TTY must block tty_ps global fallback after rejecting foreign agy registry ({tag})",
                )

            # Positive control: when P's own PID 601 holds lock_b, per-PID FD lookup still resolves B!
            os.symlink(str(lock_b), proc / "601" / "fd" / "3")
            for tag in tags:
                hit_b = tracker.resolve_session(
                    f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                )
                self.assertIsNotNone(hit_b, f"expected own lock B on {tag}")
                assert hit_b is not None
                self.assertEqual((hit_b.cli, hit_b.session_id, hit_b.matched_by), ("agy", cid_b, "tty_ps"))
            (proc / "601" / "fd" / "3").unlink()

            # 1b. Plain TTY: registered owner PID for A exited, while Q in same repo still holds lock_a.
            write_session_registry_entry(
                rt1,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_p),
                agent_pid=99601,
            )
            for tag in tags:
                self.assertIsNone(
                    tracker.resolve_session(
                        f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                    ),
                    f"plain TTY must block global fallback after dead agy owner ({tag})",
                )
            os.symlink(str(lock_b), proc / "601" / "fd" / "3")
            hit_b_dead = tracker.resolve_session(
                f"agy · ~/repo {tags[0]}", window_tty=str(pts_p), window_cwd=str(proj)
            )
            self.assertIsNotNone(hit_b_dead)
            assert hit_b_dead is not None
            self.assertEqual((hit_b_dead.cli, hit_b_dead.session_id, hit_b_dead.matched_by), ("agy", cid_b, "tty_ps"))
            (proc / "601" / "fd" / "3").unlink()

            # 1c. Multi runtime_dirs on plain TTY: rt1 has P's released record, rt2 has Q's live record.
            write_session_registry_entry(
                rt1,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_p),
                agent_pid=601,
            )
            write_session_registry_entry(
                rt2,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=str(pts_q),
                agent_pid=602,
            )
            for order in ([rt1, rt2], [rt2, rt1]):
                with mock.patch.object(tracker, "_candidate_runtime_dirs", return_value=order):
                    for tag in tags:
                        self.assertIsNone(
                            tracker.resolve_session(
                                f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                            ),
                            f"multi-rt plain TTY must not hijack A ({tag}, order={order})",
                        )
            os.symlink(str(lock_b), proc / "601" / "fd" / "3")
            with mock.patch.object(tracker, "_candidate_runtime_dirs", return_value=[rt1, rt2]):
                hit_b_multi = tracker.resolve_session(
                    f"agy · ~/repo {tags[0]}", window_tty=str(pts_p), window_cwd=str(proj)
                )
            self.assertIsNotNone(hit_b_multi)
            assert hit_b_multi is not None
            self.assertEqual((hit_b_multi.cli, hit_b_multi.session_id, hit_b_multi.matched_by), ("agy", cid_b, "tty_ps"))
            (proc / "601" / "fd" / "3").unlink()

            # 2. Darwin tmux path (non-/proc): Q took over A / dead owner / multi runtime_dirs.
            pane_tty_p = "/dev/ttys010"
            pane_tty_q = "/dev/ttys011"
            tmux_sock = "/tmp/darwin-a2-r1.sock"
            darwin_tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt1,
                proc_root=missing_proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            tty_rows_p = (
                {700, 701},
                [(701, "agy")],
                False,
                {701: 0.0},
                {701: ["agy"]},
                [(701, 700, "agy", 0.0, ["agy"])],
            )

            def _pane_p(tag: str) -> TmuxPaneInfo:
                return TmuxPaneInfo(
                    "%0", "$0", "@0", True, True, 700, pane_tty_p, tmux_sock, str(proj), f"agy {tag}"
                )

            def _alive_701_702(pid: int) -> bool:
                return pid in (701, 702)

            def _lsof_no_p_lock(pids, _proc_root=None, timeout=2.0):
                files = {p: [str(lock_a)] for p in pids if p == 702}
                cwds = {p: str(proj) for p in pids if p in (701, 702)}
                obs = {p for p in pids if p in (701, 702)}
                return files, cwds, obs

            def _lsof_p_holds_b(pids, _proc_root=None, timeout=2.0):
                files = {}
                for p in pids:
                    if p == 701:
                        files[p] = [str(lock_b)]
                    elif p == 702:
                        files[p] = [str(lock_a)]
                cwds = {p: str(proj) for p in pids if p in (701, 702)}
                obs = {p for p in pids if p in (701, 702)}
                return files, cwds, obs

            # 2a. Q took over A in pane %2 (PID 702 holds lock_a); P in pane %0 runs agy (PID 701) with 0 locks.
            write_session_registry_entry(
                rt1,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tmux_pane="%2",
                tmux_socket=tmux_sock,
                tty=pane_tty_q,
                agent_pid=702,
            )
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows_p),
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=_alive_701_702),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if _alive_701_702(p) else "dead"
                ),
                mock.patch.object(sctx, "_is_pid_alive", side_effect=_alive_701_702),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc, "_query_pids_open_files_cwds_and_observed", side_effect=_lsof_no_p_lock
                ),
            ):
                for tag in tags:
                    hit_d, auth_empty_d = darwin_tracker._resolve_tmux_active_pane_detailed(
                        _pane_p(tag), [rt1], window_title="tmux"
                    )
                    self.assertIsNone(hit_d, f"Darwin tmux must block global fallback on foreign Q reg ({tag})")
                    self.assertTrue(auth_empty_d)

            # 2b. Dead registered owner PID (99701) in Darwin tmux while Q holds lock_a in same repo.
            write_session_registry_entry(
                rt1,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tmux_pane="%0",
                tmux_socket=tmux_sock,
                tty=pane_tty_p,
                agent_pid=99701,
            )
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows_p),
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=_alive_701_702),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if _alive_701_702(p) else "dead"
                ),
                mock.patch.object(sctx, "_is_pid_alive", side_effect=_alive_701_702),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc, "_query_pids_open_files_cwds_and_observed", side_effect=_lsof_no_p_lock
                ),
            ):
                for tag in tags:
                    hit_dd, auth_empty_dd = darwin_tracker._resolve_tmux_active_pane_detailed(
                        _pane_p(tag), [rt1], window_title="tmux"
                    )
                    self.assertIsNone(hit_dd, f"Darwin tmux must block global fallback on dead owner ({tag})")
                    self.assertTrue(auth_empty_dd)

            # 2c. Multi runtime_dirs in Darwin tmux: rt1 has P released (even without tmux_pane),
            #     rt2 has Q live in %2 holding lock_a.
            write_session_registry_entry(
                rt1,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tty=pane_tty_p,
                agent_pid=701,
            )
            write_session_registry_entry(
                rt2,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tmux_pane="%2",
                tmux_socket=tmux_sock,
                tty=pane_tty_q,
                agent_pid=702,
            )
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows_p),
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=_alive_701_702),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if _alive_701_702(p) else "dead"
                ),
                mock.patch.object(sctx, "_is_pid_alive", side_effect=_alive_701_702),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc, "_query_pids_open_files_cwds_and_observed", side_effect=_lsof_no_p_lock
                ),
            ):
                for order in ([rt1, rt2], [rt2, rt1]):
                    for tag in tags:
                        hit_dm, auth_empty_dm = darwin_tracker._resolve_tmux_active_pane_detailed(
                            _pane_p(tag), order, window_title="tmux"
                        )
                        self.assertIsNone(
                            hit_dm,
                            f"Darwin tmux multi-rt must not lose negative evidence ({tag}, order={order})",
                        )
                        self.assertTrue(auth_empty_dm)

            # 2d. Positive control in Darwin tmux: when PID 701 holds its own lock_b, Stage 2b binds B!
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows_p),
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=_alive_701_702),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if _alive_701_702(p) else "dead"
                ),
                mock.patch.object(sctx, "_is_pid_alive", side_effect=_alive_701_702),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sdisc, "_query_pids_open_files_cwds_and_observed", side_effect=_lsof_p_holds_b
                ),
            ):
                for tag in tags:
                    hit_db, auth_empty_db = darwin_tracker._resolve_tmux_active_pane_detailed(
                        _pane_p(tag), [rt1, rt2], window_title="tmux"
                    )
                    self.assertIsNotNone(hit_db, f"Darwin tmux must resolve own lock B ({tag})")
                    assert hit_db is not None
                    self.assertEqual(
                        (hit_db.cli, hit_db.session_id, hit_db.matched_by),
                        ("agy", cid_b, "tmux_proc_scan"),
                    )
                    self.assertFalse(auth_empty_db)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_plain_tty_rejects_detached_tmux_pane_registry_and_resolves_own_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc, proj = root / "home", root / "rt", root / "proc", root / "repo"
            for d in (home, rt, proc, proj):
                d.mkdir(parents=True)

            pts_p = root / "pts_p"
            pts_q = root / "pts_q"
            pts_r_client = root / "pts_r_client"
            for p, mt in ((pts_p, 3000.0), (pts_q, 3100.0), (pts_r_client, 3200.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            cid_a = "abcdef01-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "已detach tmux中的会话A", mtime=4000.0)
            lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj), "普通终端P的新会话B", mtime=4100.0)
            tags = (f"[#{cid_a[:6]}]", f"[#{cid_a[:7]}]", f"[#{cid_a[:8]}]")

            # Q holds A inside a detached tmux pane "%2" (no attached tmux clients).
            _write_fake_proc(
                proc,
                902,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_q), "3": str(lock_a)},
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tmux_pane="%2",
                tmux_socket="/tmp/detached-tmux.sock",
                tty=str(pts_q),
                agent_pid=902,
            )

            # Plain terminal P (PID 901 on pts_p) holds its own session B lock, but still has A's stale tag.
            _write_fake_proc(
                proc,
                901,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_p), "3": str(lock_b)},
            )

            detached_snap = TmuxServerSnapshot(
                clients=(),
                panes=(
                    TmuxPaneInfo(
                        "%2",
                        "$0",
                        "@0",
                        True,
                        True,
                        902,
                        str(pts_q),
                        "/tmp/detached-tmux.sock",
                        str(proj),
                        f"agy {tags[2]}",
                    ),
                ),
            )
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: detached_snap,
            )

            # 1. Plain TTY P (default allow_unscoped_fallback=True) holds B -> rejects detached tmux A, hits B!
            for tag in tags:
                hit_b = tracker.resolve_session(
                    f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                )
                self.assertIsNotNone(hit_b, f"plain TTY holding B must resolve B instead of detached tmux A ({tag})")
                assert hit_b is not None
                self.assertEqual((hit_b.cli, hit_b.session_id, hit_b.matched_by), ("agy", cid_b, "tty_ps"))

            # 2. Plain TTY P running agy in same repo with NO lock -> rejects detached tmux A AND blocks global lock!
            (proc / "901" / "fd" / "3").unlink()
            for tag in tags:
                self.assertIsNone(
                    tracker.resolve_session(
                        f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                    ),
                    f"plain TTY with no lock must not bind detached tmux A ({tag})",
                )

            # 3. Even if another window R has an attached tmux client whose active pane Q (or a
            #    sibling pane on that same server) carries the exact same session tag, plain TTY P
            #    (not a tmux client) must NOT claim outer_hint_owned_by_tmux, must reject Q's
            #    tmux_pane record, and must stay scoped to P (None when unlocked, B when locked).
            for tag in tags:
                pane_q_same_tag = TmuxPaneInfo(
                    pane_id="%2",
                    session_id="$0",
                    window_id="@0",
                    window_active=True,
                    pane_active=True,
                    pane_pid=902,
                    pane_tty=str(pts_q),
                    socket_path="/tmp/detached-tmux.sock",
                    current_path=str(proj),
                    pane_title=f"agy {tag}",
                )
                attached_other_snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%2",
                            activity=1000.0,
                            client_tty=str(pts_r_client),
                            client_pid=999,
                            focused=False,
                            socket_path="/tmp/detached-tmux.sock",
                        ),
                    ),
                    panes=(pane_q_same_tag,),
                )
                tracker_other = SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=proc,
                    tmux_probe_fn=lambda snap=attached_other_snap: snap,
                )
                selected = tracker_other._select_active_tmux_target(
                    attached_other_snap,
                    f"agy · ~/repo {tag}",
                    window_tty=str(pts_p),
                )
                self.assertIsNotNone(selected)
                assert selected is not None
                self.assertEqual(selected[1].pane_id, "%2")
                self.assertIsNone(
                    tracker_other.resolve_session(
                        f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                    ),
                    f"plain TTY P must not bind tmux A via other window R's active pane ({tag})",
                )

                # Also verify sibling pane on window R's server carrying the same tag.
                sibling_snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%3",
                            activity=1000.0,
                            client_tty=str(pts_r_client),
                            client_pid=999,
                            focused=False,
                            socket_path="/tmp/detached-tmux.sock",
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            pane_id="%3",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=True,
                            pane_pid=998,
                            pane_tty=str(pts_r_client),
                            socket_path="/tmp/detached-tmux.sock",
                            current_path=str(proj),
                            pane_title="zsh",
                        ),
                        TmuxPaneInfo(
                            pane_id="%2",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=False,
                            pane_pid=902,
                            pane_tty=str(pts_q),
                            socket_path="/tmp/detached-tmux.sock",
                            current_path=str(proj),
                            pane_title=f"agy {tag}",
                        ),
                    ),
                )
                tracker_sibling = SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=proc,
                    tmux_probe_fn=lambda snap=sibling_snap: snap,
                )
                self.assertIsNone(
                    tracker_sibling.resolve_session(
                        f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                    ),
                    f"plain TTY P must not bind tmux A via other window R's sibling pane ({tag})",
                )

            os.symlink(str(lock_b), proc / "901" / "fd" / "3")
            for tag in tags:
                attached_other_snap_b = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%2",
                            activity=1000.0,
                            client_tty=str(pts_r_client),
                            client_pid=999,
                            focused=False,
                            socket_path="/tmp/detached-tmux.sock",
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            pane_id="%2",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=True,
                            pane_pid=902,
                            pane_tty=str(pts_q),
                            socket_path="/tmp/detached-tmux.sock",
                            current_path=str(proj),
                            pane_title=f"agy {tag}",
                        ),
                    ),
                )
                tracker_other_b = SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=proc,
                    tmux_probe_fn=lambda snap=attached_other_snap_b: snap,
                )
                hit_b_other = tracker_other_b.resolve_session(
                    f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                )
                self.assertIsNotNone(hit_b_other, f"plain TTY holding B must resolve B ({tag})")
                assert hit_b_other is not None
                self.assertEqual(
                    (hit_b_other.cli, hit_b_other.session_id, hit_b_other.matched_by),
                    ("agy", cid_b, "tty_ps"),
                )

            # 4. Control: unscoped title lookup (unknown window_tty="") retains detached tmux registry compatibility.
            hit_unscoped = tracker.resolve_session(f"agy · ~/repo {tags[0]}")
            self.assertIsNotNone(hit_unscoped)
            assert hit_unscoped is not None
            self.assertEqual((hit_unscoped.cli, hit_unscoped.session_id, hit_unscoped.matched_by), ("agy", cid_a, "registry"))

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_tmux_client_rejects_foreign_tmux_server_registry_and_resolves_active_pane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc, proj = root / "home", root / "rt", root / "proc", root / "repo"
            for d in (home, rt, proc, proj):
                d.mkdir(parents=True)

            pts_p_client = root / "pts_p_client"
            pts_p_pane = root / "pts_p_pane"
            pts_q_pane = root / "pts_q_pane"
            for p, mt in ((pts_p_client, 3000.0), (pts_p_pane, 3100.0), (pts_q_pane, 3200.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            sock_p = "/tmp/tmux-server-p.sock"
            sock_q = "/tmp/tmux-server-q.sock"
            cid_a = "abcdef01-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            lock_a, tp_a = _write_agy_session(home, cid_a, str(proj), "异服tmux Q的会话A", mtime=4000.0)
            lock_b, tp_b = _write_agy_session(home, cid_b, str(proj), "当前tmux P窗格的新会话B", mtime=4100.0)
            tags_a = (f"[#{cid_a[:6]}]", f"[#{cid_a[:7]}]", f"[#{cid_a[:8]}]")
            tags_b = (f"[#{cid_b[:6]}]", f"[#{cid_b[:7]}]", f"[#{cid_b[:8]}]")

            # Foreign tmux server Q pane %9 holds live session A with valid registry entry.
            _write_fake_proc(
                proc,
                912,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_q_pane), "3": str(lock_a)},
            )
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_a,
                jsonl_path=str(tp_a),
                cwd=str(proj),
                tmux_pane="%9",
                tmux_socket=sock_q,
                tty=str(pts_q_pane),
                agent_pid=912,
            )

            # Foreground tmux server P active pane %1 holds live session B (initially locked).
            _write_fake_proc(
                proc,
                911,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_p_pane), "3": str(lock_b)},
            )

            snap_p = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        session_id="$1",
                        window_id="@1",
                        pane_id="%1",
                        activity=2000.0,
                        client_tty=str(pts_p_client),
                        client_pid=910,
                        focused=True,
                        socket_path=sock_p,
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        pane_id="%1",
                        session_id="$1",
                        window_id="@1",
                        window_active=True,
                        pane_active=True,
                        pane_pid=911,
                        pane_tty=str(pts_p_pane),
                        socket_path=sock_p,
                        current_path=str(proj),
                        pane_title="agy",
                    ),
                ),
            )
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: snap_p,
            )

            # 1. Foreground TTY attached to server P (holding B), outer title has stale tag from server Q (A)
            #    with default allow_unscoped_fallback=True -> rejects foreign Q's A, resolves P's B!
            for tag in tags_a:
                hit_b = tracker.resolve_session(
                    f"agy · ~/repo {tag}", window_tty=str(pts_p_client), window_cwd=str(proj)
                )
                self.assertIsNotNone(hit_b, f"tmux server P holding B must resolve B instead of Q's A ({tag})")
                assert hit_b is not None
                self.assertEqual(
                    (hit_b.cli, hit_b.session_id, hit_b.matched_by),
                    ("agy", cid_b, "tmux_proc_scan"),
                )

            # 2. Foreground tmux server P pane runs unlocked agy in same repo -> rejects Q's A and returns None!
            (proc / "911" / "fd" / "3").unlink()
            for tag in tags_a:
                self.assertIsNone(
                    tracker.resolve_session(
                        f"agy · ~/repo {tag}", window_tty=str(pts_p_client), window_cwd=str(proj)
                    ),
                    f"unlocked tmux server P pane must not bind foreign server Q's A ({tag})",
                )

            # 2b. Darwin non-/proc path: unlocked agy in server P pane must also block global lock fallback!
            darwin_tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=root / "no_proc",
                tmux_probe_fn=lambda: snap_p,
            )
            tty_rows_p = (
                {911},
                [(911, "agy")],
                False,
                {911: 4200.0},
                {911: ["agy"]},
                [(911, 1, "agy", 4200.0, ["agy"])],
            )
            with (
                mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows_p),
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda pid: pid in (911, 912)),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda pid, _c, **_kw: "alive" if pid in (911, 912) else "dead"
                ),
                mock.patch.object(sctx, "_is_pid_alive", side_effect=lambda pid: pid in (911, 912)),
                mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                mock.patch.object(
                    sctx,
                    "_query_pids_open_files_and_cwds",
                    return_value=({911: ()}, {911: str(proj)}),
                ),
                mock.patch.object(
                    sdisc,
                    "_query_pids_open_files_cwds_and_observed",
                    return_value=({911: ()}, {911: str(proj)}, {911}),
                ),
            ):
                for tag in tags_a:
                    self.assertIsNone(
                        darwin_tracker.resolve_session(
                            f"agy · ~/repo {tag}", window_tty=str(pts_p_client), window_cwd=str(proj)
                        ),
                        f"Darwin unlocked tmux server P pane must block global lock fallback to Q's A ({tag})",
                    )

            # 3. Control: unknown window_tty="" (unscoped) retains foreign tmux server registry compatibility.
            for tag in tags_a:
                hit_unscoped = tracker.resolve_session(f"agy · ~/repo {tag}")
                self.assertIsNotNone(hit_unscoped, f"unscoped title lookup must still hit Q's A ({tag})")
                assert hit_unscoped is not None
                self.assertEqual(
                    (hit_unscoped.cli, hit_unscoped.session_id, hit_unscoped.matched_by),
                    ("agy", cid_a, "registry"),
                )

            # 4. Control: same tmux server P and same active pane %1 resolves normally via tmux_registry.
            os.symlink(str(lock_b), proc / "911" / "fd" / "3")
            write_session_registry_entry(
                rt,
                cli="agy",
                session_id=cid_b,
                jsonl_path=str(tp_b),
                cwd=str(proj),
                tmux_pane="%1",
                tmux_socket=sock_p,
                tty=str(pts_p_pane),
                agent_pid=911,
            )
            for tag in tags_b:
                hit_same = tracker.resolve_session(
                    f"agy · ~/repo {tag}", window_tty=str(pts_p_client), window_cwd=str(proj)
                )
                self.assertIsNotNone(hit_same, f"same-server same-pane tag must resolve B ({tag})")
                assert hit_same is not None
                self.assertEqual(
                    (hit_same.cli, hit_same.session_id, hit_same.matched_by),
                    ("agy", cid_b, "tmux_registry"),
                )

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_plain_tty_unhooked_stale_tag_rejects_foreign_tmux_and_preserves_control(self) -> None:
        """Regression A (Astra R2 P1 #1): plain non-tmux TTY with unhooked stale tag matching another window's tmux pane."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc, proj = root / "home", root / "rt", root / "proc", root / "repo"
            for d in (home, rt, proc, proj):
                d.mkdir(parents=True)

            pts_p = root / "pts_p"
            pts_q = root / "pts_q"
            pts_r_client = root / "pts_r_client"
            for p, mt in ((pts_p, 3000.0), (pts_q, 3100.0), (pts_r_client, 3200.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            # Unhooked Codex sessions A (in window R's tmux pane Q) and B (own session on plain TTY P).
            cx_a = "0196aaaa-1111-7111-8111-111111111111"
            cx_b = "0196bbbb-2222-7222-8222-222222222222"
            roll_a = _write_codex_rollout(home, cx_a, str(proj), "异窗tmux窗格Q中的无钩子Codex A", mtime=4000.0)
            roll_b = _write_codex_rollout(home, cx_b, str(proj), "普通终端P中的无钩子Codex B", mtime=4100.0)
            cx_tags = (f"[#{cx_a[:6]}]", f"[#{cx_a[:7]}]", f"[#{cx_a[:8]}]", cx_a)

            # No registry entries at all: Q runs unhooked Codex A inside attached tmux on window R.
            _write_fake_proc(
                proc,
                922,
                comm="codex",
                ppid=1,
                cwd=str(proj),
                cmdline=["codex"],
                fds={"0": str(pts_q), "3": str(roll_a)},
            )

            def _make_attached_snap(pane_tag: str, *, as_sibling: bool = False) -> TmuxServerSnapshot:
                pane_q = TmuxPaneInfo(
                    pane_id="%2",
                    session_id="$0",
                    window_id="@0",
                    window_active=True,
                    pane_active=not as_sibling,
                    pane_pid=922,
                    pane_tty=str(pts_q),
                    socket_path="/tmp/other-win-tmux.sock",
                    current_path=str(proj),
                    pane_title=f"codex {pane_tag}",
                )
                if not as_sibling:
                    return TmuxServerSnapshot(
                        clients=(
                            TmuxClientInfo(
                                session_id="$0",
                                window_id="@0",
                                pane_id="%2",
                                activity=2000.0,
                                client_tty=str(pts_r_client),
                                client_pid=999,
                                focused=False,
                                socket_path="/tmp/other-win-tmux.sock",
                            ),
                        ),
                        panes=(pane_q,),
                    )
                pane_other = TmuxPaneInfo(
                    pane_id="%3",
                    session_id="$0",
                    window_id="@0",
                    window_active=True,
                    pane_active=True,
                    pane_pid=998,
                    pane_tty=str(pts_r_client),
                    socket_path="/tmp/other-win-tmux.sock",
                    current_path=str(proj),
                    pane_title="zsh",
                )
                return TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%3",
                            activity=2000.0,
                            client_tty=str(pts_r_client),
                            client_pid=999,
                            focused=False,
                            socket_path="/tmp/other-win-tmux.sock",
                        ),
                    ),
                    panes=(pane_other, pane_q),
                )

            # 1a. Plain TTY P has no proc entries at all (empty TTY): must NOT enter _resolve_active_tmux_phase
            #     nor bind Q's A via global /proc title_prefix / title_uuid!
            for tag in cx_tags:
                for as_sibling in (False, True):
                    snap = _make_attached_snap(tag, as_sibling=as_sibling)
                    tracker = SessionTracker(
                        home_dir=home,
                        runtime_dir=rt,
                        proc_root=proc,
                        tmux_probe_fn=lambda s=snap: s,
                    )
                    self.assertIsNone(
                        tracker.resolve_session(
                            f"codex · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                        ),
                        f"empty plain TTY P (no proc) must return None (tag={tag}, sibling={as_sibling})",
                    )

            # 1b. Plain TTY P is an empty shell (zsh on pts_p): must return None, never Q's A.
            _write_fake_proc(
                proc,
                920,
                comm="zsh",
                ppid=1,
                cwd=str(proj),
                cmdline=["zsh"],
                fds={"0": str(pts_p)},
            )
            for tag in cx_tags:
                for as_sibling in (False, True):
                    snap = _make_attached_snap(tag, as_sibling=as_sibling)
                    tracker = SessionTracker(
                        home_dir=home,
                        runtime_dir=rt,
                        proc_root=proc,
                        tmux_probe_fn=lambda s=snap: s,
                    )
                    self.assertIsNone(
                        tracker.resolve_session(
                            f"codex · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                        ),
                        f"plain TTY P empty zsh must return None (tag={tag}, sibling={as_sibling})",
                    )

            # 2. Plain TTY P runs its own unhooked Codex session B: must resolve B, never Q's A.
            _write_fake_proc(
                proc,
                921,
                comm="codex",
                ppid=920,
                cwd=str(proj),
                cmdline=["codex"],
                fds={"0": str(pts_p), "3": str(roll_b)},
            )
            for tag in cx_tags:
                for as_sibling in (False, True):
                    snap = _make_attached_snap(tag, as_sibling=as_sibling)
                    tracker = SessionTracker(
                        home_dir=home,
                        runtime_dir=rt,
                        proc_root=proc,
                        tmux_probe_fn=lambda s=snap: s,
                    )
                    hit_b = tracker.resolve_session(
                        f"codex · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                    )
                    self.assertIsNotNone(
                        hit_b, f"plain TTY P running B must resolve B (tag={tag}, sibling={as_sibling})"
                    )
                    assert hit_b is not None
                    self.assertEqual(
                        (hit_b.cli, hit_b.session_id, hit_b.matched_by),
                        ("codex", cx_b, "tty_ps"),
                    )

            # 3. Plain TTY P runs unlocked agy in same repo while Q holds unhooked agy A (no registry):
            #    must block global lock fallback and return None!
            (proc / "921" / "fd" / "3").unlink()
            (proc / "921" / "fd" / "0").unlink()
            (proc / "921" / "comm").write_text("zsh\n", encoding="utf-8")
            (proc / "921" / "stat").write_text(
                "921 (zsh) S 920 921 921 0 921 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8"
            )
            agy_a = "abcdef01-1111-4111-8111-111111111111"
            lock_a, _tp_a = _write_agy_session(home, agy_a, str(proj), "异窗tmux无钩子agy A", mtime=4200.0)
            agy_tags = (f"[#{agy_a[:6]}]", f"[#{agy_a[:7]}]", f"[#{agy_a[:8]}]", agy_a)
            _write_fake_proc(
                proc,
                923,
                comm="agy",
                ppid=1,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_q), "3": str(lock_a)},
            )
            _write_fake_proc(
                proc,
                924,
                comm="agy",
                ppid=920,
                cwd=str(proj),
                cmdline=["agy"],
                fds={"0": str(pts_p)},
            )
            for tag in agy_tags:
                pane_q_agy = TmuxPaneInfo(
                    pane_id="%2",
                    session_id="$0",
                    window_id="@0",
                    window_active=True,
                    pane_active=True,
                    pane_pid=923,
                    pane_tty=str(pts_q),
                    socket_path="/tmp/other-win-tmux.sock",
                    current_path=str(proj),
                    pane_title=f"agy {tag}",
                )
                snap_agy = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%2",
                            activity=2000.0,
                            client_tty=str(pts_r_client),
                            client_pid=999,
                            focused=False,
                            socket_path="/tmp/other-win-tmux.sock",
                        ),
                    ),
                    panes=(pane_q_agy,),
                )
                tracker_agy = SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=proc,
                    tmux_probe_fn=lambda s=snap_agy: s,
                )
                self.assertIsNone(
                    tracker_agy.resolve_session(
                        f"agy · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                    ),
                    f"plain TTY P running unlocked agy must block global lock fallback to Q's A ({tag})",
                )

            # 4. Control: with no foreign tmux conflict, unhooked plain TTY title lookup still works
            #    for 6/7/8-char tags and full UUID!
            tracker_ctrl = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(clients=(), panes=()),
            )
            for tag in cx_tags:
                hit_ctrl = tracker_ctrl.resolve_session(
                    f"codex · ~/repo {tag}", window_tty=str(pts_p), window_cwd=str(proj)
                )
                self.assertIsNotNone(hit_ctrl, f"control unhooked plain TTY lookup must resolve ({tag})")
                assert hit_ctrl is not None
                self.assertEqual((hit_ctrl.cli, hit_ctrl.session_id), ("codex", cx_a))

    def test_darwin_tmux_sibling_pane_stale_tag_blocks_agy_global_lock_fallback(self) -> None:
        """Regression B (Astra R2 P1 #2): Darwin same tmux server switch from Q(A) to unlocked agy P blocks global lock."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proj = root / "home", root / "rt", root / "repo"
            for d in (home, rt, proj):
                d.mkdir(parents=True)

            sock = "/tmp/darwin-same-server.sock"
            pts_client = "/dev/ttys100"
            pts_pane_p = "/dev/ttys101"
            pts_pane_q = "/dev/ttys102"

            cid_a = "abcdef01-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            _lock_a, _tp_a = _write_agy_session(home, cid_a, str(proj), "同服后台窗格Q的会话A", mtime=4000.0)
            lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj), "当前活动窗格P的新会话B", mtime=4100.0)
            tags_a = (f"[#{cid_a[:6]}]", f"[#{cid_a[:7]}]", f"[#{cid_a[:8]}]")

            tty_rows_p = (
                {931},
                [(931, "agy")],
                False,
                {931: 4200.0},
                {931: ["agy"]},
                [(931, 1, "agy", 4200.0, ["agy"])],
            )

            for tag in tags_a:
                snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%1",
                            activity=2000.0,
                            client_tty=pts_client,
                            client_pid=930,
                            focused=True,
                            socket_path=sock,
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            pane_id="%1",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=True,
                            pane_pid=931,
                            pane_tty=pts_pane_p,
                            socket_path=sock,
                            current_path=str(proj),
                            pane_title="agy",
                        ),
                        TmuxPaneInfo(
                            pane_id="%2",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=False,
                            pane_pid=932,
                            pane_tty=pts_pane_q,
                            socket_path=sock,
                            current_path=str(proj),
                            pane_title=f"agy {tag}",
                        ),
                    ),
                )
                darwin_tracker = SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=root / "no_proc",
                    tmux_probe_fn=lambda s=snap: s,
                )

                # 1. Active pane P runs unlocked agy in same repo -> Darwin Stage 2b blocks global lock fallback!
                with (
                    mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows_p),
                    mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda pid: pid in (931, 932)),
                    mock.patch.object(
                        sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda pid, _c, **_kw: "alive" if pid in (931, 932) else "dead"
                    ),
                    mock.patch.object(sctx, "_is_pid_alive", side_effect=lambda pid: pid in (931, 932)),
                    mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                    mock.patch.object(
                        sctx,
                        "_query_pids_open_files_and_cwds",
                        return_value=({931: ()}, {931: str(proj)}),
                    ),
                    mock.patch.object(
                        sdisc,
                        "_query_pids_open_files_cwds_and_observed",
                        return_value=({931: ()}, {931: str(proj)}, {931}),
                    ),
                ):
                    for w_tty in (pts_client, ""):
                        self.assertIsNone(
                            darwin_tracker.resolve_session(
                                f"agy · ~/repo {tag}", window_tty=w_tty, window_cwd=str(proj)
                            ),
                            f"Darwin unlocked tmux pane P must not steal sibling Q's A ({tag}, tty={w_tty!r})",
                        )

                # 2. Active pane P holds its own session B lock -> resolves B via tmux_proc_scan!
                with (
                    mock.patch.object(sctx, "_list_tty_processes_detailed", return_value=tty_rows_p),
                    mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda pid: pid in (931, 932)),
                    mock.patch.object(
                        sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda pid, _c, **_kw: "alive" if pid in (931, 932) else "dead"
                    ),
                    mock.patch.object(sctx, "_is_pid_alive", side_effect=lambda pid: pid in (931, 932)),
                    mock.patch.object(sdisc, "is_agy_presence_lock_held_nonproc", return_value=True),
                    mock.patch.object(
                        sctx,
                        "_query_pids_open_files_and_cwds",
                        return_value=({931: (str(lock_b),)}, {931: str(proj)}),
                    ),
                    mock.patch.object(
                        sdisc,
                        "_query_pids_open_files_cwds_and_observed",
                        return_value=({931: (str(lock_b),)}, {931: str(proj)}, {931}),
                    ),
                ):
                    for w_tty in (pts_client, ""):
                        hit_b = darwin_tracker.resolve_session(
                            f"agy · ~/repo {tag}", window_tty=w_tty, window_cwd=str(proj)
                        )
                        self.assertIsNotNone(
                            hit_b,
                            f"Darwin tmux pane P holding B lock must resolve B ({tag}, tty={w_tty!r})",
                        )
                        assert hit_b is not None
                        self.assertEqual(
                            (hit_b.cli, hit_b.session_id, hit_b.matched_by),
                            ("agy", cid_b, "tmux_proc_scan"),
                        )

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_wsl_unknown_tty_multi_tmux_clients_keeps_first_client_on_sibling_stale_tag(self) -> None:
        """Regression (Astra R3): WSL2 unknown TTY keeps project-matched client P instead of reselecting busier Q."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            proj_p, proj_q = root / "alpha_proj", root / "beta_proj"
            for d in (home, rt, proc, proj_p, proj_q):
                d.mkdir(parents=True)

            pts_p_cur = root / "pts_p_cur"
            pts_p_sib = root / "pts_p_sib"
            pts_q_cur = root / "pts_q_cur"
            pts_client_p = root / "pts_client_p"
            pts_client_q = root / "pts_client_q"
            for p, mt in (
                (pts_p_cur, 3000.0),
                (pts_p_sib, 3100.0),
                (pts_q_cur, 3200.0),
                (pts_client_p, 3300.0),
                (pts_client_q, 3400.0),
            ):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            cid_a = "abcdef01-1111-4111-8111-111111111111"
            cid_b = "bbbb2222-2222-4222-8222-222222222222"
            cid_c = "cccc3333-3333-4333-8333-333333333333"
            lock_a, _tp_a = _write_agy_session(home, cid_a, str(proj_p), "前台P同服兄弟窗格旧会话A", mtime=4000.0)
            lock_b, _tp_b = _write_agy_session(home, cid_b, str(proj_p), "前台P当前窗格新会话B", mtime=4100.0)
            lock_c, _tp_c = _write_agy_session(home, cid_c, str(proj_q), "后台更活跃客户端Q的会话C", mtime=4200.0)
            tags_a = (f"[#{cid_a[:6]}]", f"[#{cid_a[:7]}]", f"[#{cid_a[:8]}]")

            # P's sibling pane holds A; background client Q holds C.
            _write_fake_proc(
                proc,
                942,
                comm="agy",
                ppid=1,
                cwd=str(proj_p),
                cmdline=["agy"],
                fds={"0": str(pts_p_sib), "3": str(lock_a)},
            )
            _write_fake_proc(
                proc,
                943,
                comm="agy",
                ppid=1,
                cwd=str(proj_q),
                cmdline=["agy"],
                fds={"0": str(pts_q_cur), "3": str(lock_c)},
            )

            sock_p = "/tmp/wsl-tmux-p.sock"
            sock_q = "/tmp/wsl-tmux-q.sock"

            def _make_snap(tag: str, *, same_server: bool) -> TmuxServerSnapshot:
                q_sock = sock_p if same_server else sock_q
                q_sess = "$1" if same_server else "$0"
                q_win = "@1" if same_server else "@0"
                q_pane = "%3" if same_server else "%1"
                return TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%1",
                            activity=1000.0,
                            client_tty=str(pts_client_p),
                            client_pid=940,
                            focused=False,
                            socket_path=sock_p,
                        ),
                        TmuxClientInfo(
                            session_id=q_sess,
                            window_id=q_win,
                            pane_id=q_pane,
                            activity=5000.0,
                            client_tty=str(pts_client_q),
                            client_pid=950,
                            focused=True,
                            socket_path=q_sock,
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            pane_id="%1",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=True,
                            pane_pid=941,
                            pane_tty=str(pts_p_cur),
                            socket_path=sock_p,
                            current_path=str(proj_p),
                            pane_title="agy",
                        ),
                        TmuxPaneInfo(
                            pane_id="%2",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=False,
                            pane_pid=942,
                            pane_tty=str(pts_p_sib),
                            socket_path=sock_p,
                            current_path=str(proj_p),
                            pane_title=f"agy {tag}",
                        ),
                        TmuxPaneInfo(
                            pane_id=q_pane,
                            session_id=q_sess,
                            window_id=q_win,
                            window_active=True,
                            pane_active=True,
                            pane_pid=943,
                            pane_tty=str(pts_q_cur),
                            socket_path=q_sock,
                            current_path=str(proj_q),
                            pane_title="agy",
                        ),
                    ),
                )

            # 1. Foreground client P's active pane holds its own session B lock:
            #    must keep P (selected by project dir name) and resolve B, never reselect busier Q -> C.
            _write_fake_proc(
                proc,
                941,
                comm="agy",
                ppid=1,
                cwd=str(proj_p),
                cmdline=["agy"],
                fds={"0": str(pts_p_cur), "3": str(lock_b)},
            )
            for same_server in (True, False):
                for tag in tags_a:
                    snap = _make_snap(tag, same_server=same_server)
                    tracker = SessionTracker(
                        home_dir=home,
                        runtime_dir=rt,
                        proc_root=proc,
                        tmux_probe_fn=lambda s=snap: s,
                    )
                    hit_b = tracker.resolve_session(
                        f"agy · ~/alpha_proj {tag}", window_tty="", window_cwd=""
                    )
                    self.assertIsNotNone(
                        hit_b,
                        f"WSL2 unknown TTY must retain P and resolve B (same_server={same_server}, tag={tag})",
                    )
                    assert hit_b is not None
                    self.assertEqual(
                        (hit_b.cli, hit_b.session_id, hit_b.matched_by),
                        ("agy", cid_b, "tmux_proc_scan"),
                        f"must resolve P's own B, not Q's C or sibling A (same_server={same_server}, tag={tag})",
                    )

            # 2. Foreground client P's active pane runs unlocked agy (no lock fd):
            #    must still keep P AND block agy global lock fallback -> return None (neither A nor C).
            (proc / "941" / "fd" / "3").unlink()
            lock_b.unlink()
            for same_server in (True, False):
                for tag in tags_a:
                    snap = _make_snap(tag, same_server=same_server)
                    tracker = SessionTracker(
                        home_dir=home,
                        runtime_dir=rt,
                        proc_root=proc,
                        tmux_probe_fn=lambda s=snap: s,
                    )
                    self.assertIsNone(
                        tracker.resolve_session(
                            f"agy · ~/alpha_proj {tag}", window_tty="", window_cwd=""
                        ),
                        f"WSL2 unlocked agy on P must return None, never steal A or reselect Q->C (same_server={same_server}, tag={tag})",
                    )

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_short_6_and_7_char_tags_unregistered_proc_storage_and_pane_ambiguity(self) -> None:
        from agent_voice_input.session_model import SessionState

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, rt2, proc = root / "home", root / "rt", root / "rt2", root / "proc"
            missing_proc = root / "missing_proc"
            repo_a, repo_b = root / "repo_a", root / "repo_b"
            for d in (home, rt, rt2, proc, repo_a, repo_b):
                d.mkdir(parents=True)

            pts_1, pts_2 = root / "pts_1", root / "pts_2"
            for p, mt in ((pts_1, 3000.0), (pts_2, 3100.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            sid_a = "0196abc1-1111-4111-8111-111111111111"
            sid_b = "0196abc2-2222-4222-8222-222222222222"
            jf_a = _write_codex_rollout(home, sid_a, str(repo_a), "session A", mtime=4000.0)
            jf_b = _write_codex_rollout(home, sid_b, str(repo_b), "session B", mtime=4100.0)

            _write_fake_proc(
                proc,
                951,
                comm="codex",
                ppid=1,
                cwd=str(repo_a),
                cmdline=["codex"],
                fds={"0": str(pts_1), "3": str(jf_a)},
            )
            _write_fake_proc(
                proc,
                952,
                comm="codex",
                ppid=1,
                cwd=str(repo_b),
                cmdline=["codex"],
                fds={"0": str(pts_2), "3": str(jf_b)},
            )

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )

            # 1. Unregistered dual live /proc candidates: 6/7-char tags fail closed regardless of activity order;
            #    8-char tags and full UUID remain unambiguous.
            for mtime_a, mtime_b in ((4000.0, 4100.0), (4200.0, 4100.0)):
                os.utime(jf_a, (mtime_a, mtime_a))
                os.utime(jf_b, (mtime_b, mtime_b))
                os.utime(pts_1, (mtime_a, mtime_a))
                os.utime(pts_2, (mtime_b, mtime_b))
                for title in (
                    "codex · ~/repo_a [#0196ab]",
                    "codex · ~/repo_a [#0196abc]",
                    "~/repo_a [§0196ab]",
                    "~/repo_a [§0196abc]",
                ):
                    self.assertIsNone(
                        tracker.resolve_session(title),
                        f"unregistered 6/7-char tag must fail closed for {title}",
                    )
                hit_a8 = tracker.resolve_session("codex · ~/repo_a [#0196abc1]")
                hit_b8 = tracker.resolve_session("codex · ~/repo_b [#0196abc2]")
                hit_au = tracker.resolve_session(f"codex · {sid_a}")
                self.assertIsNotNone(hit_a8)
                self.assertIsNotNone(hit_b8)
                self.assertIsNotNone(hit_au)
                assert hit_a8 is not None and hit_b8 is not None and hit_au is not None
                self.assertEqual(hit_a8.session_id, sid_a)
                self.assertEqual(hit_b8.session_id, sid_b)
                self.assertEqual(hit_au.session_id, sid_a)

            # 2. Unregistered storage-only path (no /proc, e.g. macOS): 6/7-char tags fail closed; 8-char works.
            tracker_no_proc = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=missing_proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            for title in ("codex [#0196ab]", "codex [#0196abc]"):
                self.assertIsNone(tracker_no_proc.resolve_session(title))
            hit_np8 = tracker_no_proc.resolve_session("codex [#0196abc1]")
            self.assertIsNotNone(hit_np8)
            assert hit_np8 is not None
            self.assertEqual(hit_np8.session_id, sid_a)

            # 3. Same SID registered across multiple runtime dirs (rt + rt2): NOT ambiguous for 6/7-char tags.
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_a,
                jsonl_path=str(jf_a),
                cwd=str(repo_a),
                tty=str(pts_1),
                agent_pid=951,
            )
            write_session_registry_entry(
                rt2,
                cli="codex",
                session_id=sid_a,
                jsonl_path=str(jf_a),
                cwd=str(repo_a),
                tty=str(pts_1),
                agent_pid=951,
            )
            for tag in ("[#0196ab]", "[#0196abc]"):
                hint_dup = parse_window_title_hint(f"codex · ~/repo_a {tag}")
                assert hint_dup is not None
                hit_dup, verdict_dup = _lookup_in_registry_detailed(
                    hint_dup, [rt, rt2], home, proc
                )
                self.assertIsNotNone(hit_dup)
                assert hit_dup is not None
                self.assertEqual(hit_dup.match.session_id, sid_a)
                self.assertEqual(verdict_dup, EMPTY_REGISTRY_VERDICT)

            # 4. Tmux pane with TWO colliding live processes inside the same pane: 6/7-char pane tag must fail closed
            #    (must NOT escape to Stage 2a mtime disambiguation).
            _write_fake_proc(
                proc,
                960,
                comm="bash",
                ppid=1,
                cwd=str(repo_a),
                cmdline=["bash"],
                fds={"0": str(pts_1)},
            )
            _write_fake_proc(
                proc,
                961,
                comm="codex",
                ppid=960,
                cwd=str(repo_a),
                cmdline=["codex"],
                fds={"0": str(pts_1), "3": str(jf_a)},
            )
            _write_fake_proc(
                proc,
                962,
                comm="codex",
                ppid=960,
                cwd=str(repo_a),
                cmdline=["codex"],
                fds={"0": str(pts_1), "3": str(jf_b)},
            )
            pane_dual = TmuxPaneInfo(
                "%5", "$0", "@0", True, True, 960, str(pts_1), "/tmp/dual.sock", str(repo_a), "codex [#0196abc]"
            )
            # Clear registry so Stage 1a hits _lookup_by_short_prefix against pane_proc_cands
            for f in (rt / "sessions").glob("*.json"):
                f.unlink()
            hit_pane_dual, _ = tracker._resolve_tmux_active_pane_detailed(pane_dual, [rt])
            self.assertIsNone(hit_pane_dual)

            # 5. Positive control: independent pane positive evidence (single live process in pane) still resolves
            #    even when global registry has colliding 6-char entries!
            _write_fake_proc(
                proc,
                970,
                comm="bash",
                ppid=1,
                cwd=str(repo_a),
                cmdline=["bash"],
                fds={"0": str(pts_1)},
            )
            _write_fake_proc(
                proc,
                971,
                comm="codex",
                ppid=970,
                cwd=str(repo_a),
                cmdline=["codex"],
                fds={"0": str(pts_1), "3": str(jf_a)},
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_a,
                jsonl_path=str(jf_a),
                cwd=str(repo_a),
                tty=str(pts_1),
                agent_pid=971,
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_b,
                jsonl_path=str(jf_b),
                cwd=str(repo_b),
                tty=str(pts_2),
                agent_pid=952,
            )
            pane_single = TmuxPaneInfo(
                "%6", "$0", "@0", True, True, 970, str(pts_1), "/tmp/single.sock", str(repo_a), "codex [#0196ab]"
            )
            hit_pane_single, _ = tracker._resolve_tmux_active_pane_detailed(pane_single, [rt])
            self.assertIsNotNone(hit_pane_single)
            assert hit_pane_single is not None
            self.assertEqual(hit_pane_single.session_id, sid_a)

            # 6. Cached remote state lookup: 2 cached sessions sharing 6/7-char prefix fail closed; 8-char resolves.
            st_a = SessionState(
                session_key=f"remote:box:codex:{sid_a}",
                cli="codex",
                session_id=sid_a,
                jsonl_path="",
                cwd=str(repo_a),
                is_remote=True,
                host_name="box",
            )
            st_b = SessionState(
                session_key=f"remote:box:codex:{sid_b}",
                cli="codex",
                session_id=sid_b,
                jsonl_path="",
                cwd=str(repo_b),
                is_remote=True,
                host_name="box",
            )
            tracker._states[st_a.session_key] = st_a
            tracker._states[st_b.session_key] = st_b
            self.assertIsNone(
                tracker._find_cached_remote_state("box", hint=parse_window_title_hint("codex [#0196ab]"))
            )
            self.assertIsNone(
                tracker._find_cached_remote_state("box", hint=parse_window_title_hint("codex [#0196abc]"))
            )
            cached_8 = tracker._find_cached_remote_state(
                "box", hint=parse_window_title_hint("codex [#0196abc1]")
            )
            self.assertIsNotNone(cached_8)
            assert cached_8 is not None
            self.assertEqual(cached_8.session_id, sid_a)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_local_tmux_same_pane_registry_and_darwin_short_tag_ambiguity(self) -> None:
        """When a 6/7-char pane title tag is ambiguous in the registry, Stage 1b/2a/2b must block
        picking by mtime/order if >1 distinct matching (cli, session_id) live inside active_pane
        (across pane-bound registry + /proc + Darwin fallback), while still recovering when
        active_pane has a unique positive identity despite global registry ambiguity."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            missing_proc = root / "missing_proc"
            repo_a, repo_b = root / "repo_a", root / "repo_b"
            for d in (home, rt, proc, repo_a, repo_b):
                d.mkdir(parents=True)

            pts_1, pts_2 = root / "pts_1", root / "pts_2"
            for p, mt in ((pts_1, 3000.0), (pts_2, 3100.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            sid_a = "0196abc1-1111-4111-8111-111111111111"
            sid_b = "0196abc2-2222-4222-8222-222222222222"
            jf_a = _write_codex_rollout(home, sid_a, str(repo_a), "session A", mtime=4000.0)
            jf_b = _write_codex_rollout(home, sid_b, str(repo_b), "session B", mtime=4200.0)

            # Active pane %5 with TWO live codex processes matching [#0196ab]
            _write_fake_proc(proc, 960, comm="bash", ppid=1, cwd=str(repo_a), cmdline=["bash"], fds={"0": str(pts_1)})
            _write_fake_proc(
                proc, 961, comm="codex", ppid=960, cwd=str(repo_a), cmdline=["codex"], fds={"0": str(pts_1), "3": str(jf_a)}
            )
            _write_fake_proc(
                proc, 962, comm="codex", ppid=960, cwd=str(repo_a), cmdline=["codex"], fds={"0": str(pts_1), "3": str(jf_b)}
            )
            # Separate pane %6 with only ONE live codex process (sid_a) + external pane %9 (sid_b)
            _write_fake_proc(proc, 970, comm="bash", ppid=1, cwd=str(repo_a), cmdline=["bash"], fds={"0": str(pts_1)})
            _write_fake_proc(
                proc, 971, comm="codex", ppid=970, cwd=str(repo_a), cmdline=["codex"], fds={"0": str(pts_1), "3": str(jf_a)}
            )
            _write_fake_proc(
                proc, 982, comm="codex", ppid=1, cwd=str(repo_b), cmdline=["codex"], fds={"0": str(pts_2), "3": str(jf_b)}
            )

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            pane_dual = TmuxPaneInfo(
                "%5", "$0", "@0", True, True, 960, str(pts_1), "/tmp/dual.sock", str(repo_a), "codex [#0196ab]"
            )

            # 1. Two colliding registry records both bound to %5 -> Stage 1b AND Stage 2a must both be blocked!
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_a,
                jsonl_path=str(jf_a),
                cwd=str(repo_a),
                tty=str(pts_1),
                tmux_pane="%5",
                tmux_socket="/tmp/dual.sock",
                agent_pid=961,
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_b,
                jsonl_path=str(jf_b),
                cwd=str(repo_a),
                tty=str(pts_1),
                tmux_pane="%5",
                tmux_socket="/tmp/dual.sock",
                agent_pid=962,
            )
            hit_dual_reg, auth_dual_reg = tracker._resolve_tmux_active_pane_detailed(pane_dual, [rt])
            self.assertIsNone(hit_dual_reg)
            self.assertTrue(auth_dual_reg)

            # 2. One registry record bound to %5 (sid_a) + sibling live /proc candidate (sid_b) in %5
            #    while global registry has sid_b bound elsewhere -> still >1 matching IDs inside %5 -> blocked!
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_b,
                jsonl_path=str(jf_b),
                cwd=str(repo_b),
                tty=str(pts_2),
                tmux_pane="%9",
                tmux_socket="/tmp/dual.sock",
                agent_pid=982,
            )
            hit_mix, auth_mix = tracker._resolve_tmux_active_pane_detailed(pane_dual, [rt])
            self.assertIsNone(hit_mix)
            self.assertTrue(auth_mix)

            # 3. Positive control: global registry ambiguity (%6 -> sid_a, %9 -> sid_b), active pane %6 has
            #    only ONE matching identity -> recovers sid_a via Stage 1b tmux_registry!
            for f in (rt / "sessions").glob("*.json"):
                f.unlink()
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_a,
                jsonl_path=str(jf_a),
                cwd=str(repo_a),
                tty=str(pts_1),
                tmux_pane="%6",
                tmux_socket="/tmp/single.sock",
                agent_pid=971,
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_b,
                jsonl_path=str(jf_b),
                cwd=str(repo_b),
                tty=str(pts_2),
                tmux_pane="%9",
                tmux_socket="/tmp/single.sock",
                agent_pid=982,
            )
            pane_single = TmuxPaneInfo(
                "%6", "$0", "@0", True, True, 970, str(pts_1), "/tmp/single.sock", str(repo_a), "codex [#0196ab]"
            )
            hit_pos, auth_pos = tracker._resolve_tmux_active_pane_detailed(pane_single, [rt])
            self.assertFalse(auth_pos)
            self.assertIsNotNone(hit_pos)
            assert hit_pos is not None
            self.assertEqual((hit_pos.session_id, hit_pos.matched_by), (sid_a, "tmux_registry"))

            # 4. Darwin (non-/proc) Stage 2b & Stage 1b+2b:
            #    4a. Two Darwin agents in active pane matching short tag -> must NOT pick first in loop!
            #    4b. Global registry ambiguity, single Darwin agent in active pane -> recovers unique session!
            tracker_darwin = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=missing_proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            pane_darwin = TmuxPaneInfo(
                "%7", "$0", "@0", True, True, 800, "/dev/ttys007", "/tmp/d.sock", str(repo_a), "codex [#0196ab]"
            )
            match_a = SessionMatch("codex", sid_a, str(jf_a), str(repo_a), "tmux_proc_scan", jsonl_mtime=4000.0)
            match_b = SessionMatch("codex", sid_b, str(jf_b), str(repo_a), "tmux_proc_scan", jsonl_mtime=4200.0)

            def _fake_find_storage(cli_kind, **kw):
                del cli_kind
                pid = kw.get("agent_pid", 0)
                if pid == 801:
                    return match_a
                if pid == 802:
                    return match_b
                return None

            with (
                mock.patch("agent_voice_input.session_ctx._is_pid_alive", return_value=True),
                mock.patch(
                    "agent_voice_input.session_ctx._query_pids_open_files_and_cwds",
                    return_value=({}, {801: str(repo_a), 802: str(repo_a)}),
                ),
                mock.patch(
                    "agent_voice_input.session_ctx._find_storage_session_for_cli",
                    side_effect=_fake_find_storage,
                ),
            ):
                # 4a: Dual Darwin processes (801 -> sid_a, 802 -> sid_b) in same pane %7 -> blocked!
                with mock.patch(
                    "agent_voice_input.session_ctx._list_tty_processes_detailed",
                    return_value=(
                        {800, 801, 802},
                        [(801, "codex"), (802, "codex")],
                        set(),
                        {801: 100.0, 802: 101.0},
                        {801: ["codex"], 802: ["codex"]},
                        [(801, 800, "codex", 100.0, ["codex"]), (802, 800, "codex", 101.0, ["codex"])],
                    ),
                ):
                    hit_d_dual, auth_d_dual = tracker_darwin._resolve_tmux_active_pane_detailed(pane_darwin, [rt])
                    self.assertIsNone(hit_d_dual)
                    self.assertTrue(auth_d_dual)

                # 4b: Global registry ambiguity, single Darwin process (801 -> sid_a) in %7 -> recovers sid_a!
                with mock.patch(
                    "agent_voice_input.session_ctx._list_tty_processes_detailed",
                    return_value=(
                        {800, 801},
                        [(801, "codex")],
                        set(),
                        {801: 100.0},
                        {801: ["codex"]},
                        [(801, 800, "codex", 100.0, ["codex"])],
                    ),
                ):
                    hit_d_one, auth_d_one = tracker_darwin._resolve_tmux_active_pane_detailed(pane_darwin, [rt])
                    self.assertFalse(auth_d_one)
                    self.assertIsNotNone(hit_d_one)
                    assert hit_d_one is not None
                    self.assertEqual((hit_d_one.session_id, hit_d_one.matched_by), (sid_a, "tmux_proc_scan"))

            # 5. Single STALE/EXITED registry record C (no global registry ambiguity) + dual live
            #    colliding candidates A & B inside active pane -> MUST block on 6/7-char tags!
            sid_c = "0196abc3-3333-4333-8333-333333333333"
            jf_c = _write_codex_rollout(home, sid_c, str(repo_a), "stale session C", mtime=3900.0)
            for f in (rt / "sessions").glob("*.json"):
                f.unlink()
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_c,
                jsonl_path=str(jf_c),
                cwd=str(repo_a),
                tty=str(pts_1),
                tmux_pane="%5",
                tmux_socket="/tmp/dual.sock",
                agent_pid=99961,  # dead PID -> saw_stale_exited=True, pane_reg_ambiguous=[]
            )
            for short_title in ("codex [#0196ab]", "codex [#0196abc]"):
                pane_stale_dual = TmuxPaneInfo(
                    "%5", "$0", "@0", True, True, 960, str(pts_1), "/tmp/dual.sock", str(repo_a), short_title
                )
                hit_sd, auth_sd = tracker._resolve_tmux_active_pane_detailed(pane_stale_dual, [rt])
                self.assertIsNone(hit_sd, f"stale reg + dual live pane must block for {short_title}")
                self.assertTrue(auth_sd)

            # Same check on Darwin (stale single registry record + dual live Darwin agents in %7)
            with (
                mock.patch.object(sctx, "_is_pid_alive", side_effect=lambda p: p in (800, 801, 802)),
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda p: p in (800, 801, 802)),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if p in (800, 801, 802) else "dead"
                ),
                mock.patch(
                    "agent_voice_input.session_ctx._query_pids_open_files_and_cwds",
                    return_value=({}, {801: str(repo_a), 802: str(repo_a)}),
                ),
                mock.patch(
                    "agent_voice_input.session_ctx._find_storage_session_for_cli",
                    side_effect=_fake_find_storage,
                ),
                mock.patch(
                    "agent_voice_input.session_ctx._list_tty_processes_detailed",
                    return_value=(
                        {800, 801, 802},
                        [(801, "codex"), (802, "codex")],
                        set(),
                        {801: 100.0, 802: 101.0},
                        {801: ["codex"], 802: ["codex"]},
                        [(801, 800, "codex", 100.0, ["codex"]), (802, 800, "codex", 101.0, ["codex"])],
                    ),
                ),
            ):
                hit_d_stale, auth_d_stale = tracker_darwin._resolve_tmux_active_pane_detailed(pane_darwin, [rt])
                self.assertIsNone(hit_d_stale)
                self.assertTrue(auth_d_stale)

            # 6. Single VALID live registry record A bound to %5 + unregistered live sibling B in %5
            #    sharing 6/7-char prefix -> Stage 1a MUST NOT return A early; MUST block (None, True),
            #    while 8-char tag [#0196abc1] still resolves A cleanly!
            for f in (rt / "sessions").glob("*.json"):
                f.unlink()
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_a,
                jsonl_path=str(jf_a),
                cwd=str(repo_a),
                tty=str(pts_1),
                tmux_pane="%5",
                tmux_socket="/tmp/dual.sock",
                agent_pid=961,
            )
            for short_title in ("codex [#0196ab]", "codex [#0196abc]"):
                pane_one_reg_dual = TmuxPaneInfo(
                    "%5", "$0", "@0", True, True, 960, str(pts_1), "/tmp/dual.sock", str(repo_a), short_title
                )
                hit_1r, auth_1r = tracker._resolve_tmux_active_pane_detailed(pane_one_reg_dual, [rt])
                self.assertIsNone(hit_1r, f"single valid reg + sibling live proc must block for {short_title}")
                self.assertTrue(auth_1r)

            pane_8char = TmuxPaneInfo(
                "%5", "$0", "@0", True, True, 960, str(pts_1), "/tmp/dual.sock", str(repo_a), "codex [#0196abc1]"
            )
            hit_8, auth_8 = tracker._resolve_tmux_active_pane_detailed(pane_8char, [rt])
            self.assertFalse(auth_8)
            self.assertIsNotNone(hit_8)
            assert hit_8 is not None
            self.assertEqual((hit_8.session_id, hit_8.matched_by), (sid_a, "tmux_registry"))

            # Same single-valid-reg check on Darwin (%7: PID 801 registered):
            # - Positive control (only PID 801 active) -> Stage 1a valid hit released via tmux_registry
            # - Dual-candidate check (PID 801 + unregistered colliding sibling PID 802) -> blocked (None, True)
            for f in (rt / "sessions").glob("*.json"):
                f.unlink()
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=sid_a,
                jsonl_path=str(jf_a),
                cwd=str(repo_a),
                tty="/dev/ttys007",
                tmux_pane="%7",
                tmux_socket="/tmp/d.sock",
                agent_pid=801,
            )
            with (
                mock.patch.object(sctx, "_is_pid_alive", side_effect=lambda p: p in (800, 801, 802)),
                mock.patch.object(sreg, "_is_same_user_pid_alive", side_effect=lambda p: p in (800, 801, 802)),
                mock.patch.object(
                    sreg, "_probe_nonproc_cli_pid_state", side_effect=lambda p, _c, **_kw: "alive" if p in (800, 801, 802) else "dead"
                ),
                mock.patch(
                    "agent_voice_input.session_ctx._query_pids_open_files_and_cwds",
                    return_value=({}, {801: str(repo_a), 802: str(repo_a)}),
                ),
                mock.patch(
                    "agent_voice_input.session_ctx._find_storage_session_for_cli",
                    side_effect=_fake_find_storage,
                ),
            ):
                with mock.patch(
                    "agent_voice_input.session_ctx._list_tty_processes_detailed",
                    return_value=(
                        {800, 801},
                        [(801, "codex")],
                        set(),
                        {801: 100.0},
                        {801: ["codex"]},
                        [(801, 800, "codex", 100.0, ["codex"])],
                    ),
                ):
                    hit_d_only, auth_d_only = tracker_darwin._resolve_tmux_active_pane_detailed(
                        pane_darwin, [rt]
                    )
                    self.assertFalse(auth_d_only)
                    self.assertIsNotNone(hit_d_only)
                    assert hit_d_only is not None
                    self.assertEqual((hit_d_only.session_id, hit_d_only.matched_by), (sid_a, "tmux_registry"))

                with mock.patch(
                    "agent_voice_input.session_ctx._list_tty_processes_detailed",
                    return_value=(
                        {800, 801, 802},
                        [(801, "codex"), (802, "codex")],
                        set(),
                        {801: 100.0, 802: 101.0},
                        {801: ["codex"], 802: ["codex"]},
                        [(801, 800, "codex", 100.0, ["codex"]), (802, 800, "codex", 101.0, ["codex"])],
                    ),
                ):
                    hit_d_1r, auth_d_1r = tracker_darwin._resolve_tmux_active_pane_detailed(pane_darwin, [rt])
                    self.assertIsNone(hit_d_1r)
                    self.assertTrue(auth_d_1r)

    def test_registry_verdict_value_semantics(self) -> None:
        from dataclasses import FrozenInstanceError

        self.assertEqual(EMPTY_REGISTRY_VERDICT, RegistryVerdict())
        self.assertFalse(EMPTY_REGISTRY_VERDICT.blocks_agy_global_lock_fallback)
        self.assertFalse(RegistryVerdict(stale_exited=True).blocks_agy_global_lock_fallback)
        for flag in (
            "agy_switch_unresolved",
            "agy_owner_unverified",
            "agy_lock_released",
            "agy_reg_rejected",
            "ambiguous",
        ):
            self.assertTrue(RegistryVerdict(**{flag: True}).blocks_agy_global_lock_fallback)

        merged = RegistryVerdict(stale_exited=True, agy_lock_released=True).merge(
            RegistryVerdict(agy_owner_unverified=True, ambiguous=True)
        )
        self.assertEqual(
            merged,
            RegistryVerdict(
                stale_exited=True,
                agy_lock_released=True,
                agy_owner_unverified=True,
                ambiguous=True,
            ),
        )
        with self.assertRaises(FrozenInstanceError):
            merged.ambiguous = False  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
