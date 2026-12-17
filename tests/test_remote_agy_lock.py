"""Deterministic regression tests for SSH remote ``agy`` presence-lock verification.

Covers:
- ``_inspect_remote_agy_lock`` 4-state semantics (``valid``, ``lock_released``,
  ``owner_unverified``, ``invalid``), symlinked ``~/.gemini``, ``(deleted)`` FDs,
  ``FileNotFoundError`` vs ``PermissionError``, no extra ``flock`` on ``/proc`` hosts,
  and ``owner_pid == 0`` / non-``/proc`` ``flock`` fallback.
- Local ``session_discovery._inspect_agy_root_meta`` vs remote ``_inspect_remote_agy_lock``
  symmetry on the exact same mock ``/proc`` fixture.
- Non-tmux ``_lookup_by_token`` fail-closed blocking of Step 2 ``/proc`` & Step 3 ``_is_flock_held``,
  multi-runtime-dir order independence, dead vs live PID conflict, mixed CLI, 6/7/8/UUID tags,
  malformed PIDs (``bool``, negative, non-numeric), and verified live-lock 0-turn transcripts.
- Remote ``tmux`` ``pane_cands`` early-return closure (``raw_tok == p_tok``, ``raw_tok == ""``,
  different outer token, ``owner_unverified``, neighbor pane isolation, live-lock 0-turn).
- Consumer contract (``decode_probe_stdout`` + ``_apply_remote_probe_response``) and real
  compressed-stdin ``python3 -`` subprocess parity.
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_voice_input import _remote_probe, session_discovery
from agent_voice_input.config import RemoteConfig, RemoteHostConfig
from agent_voice_input.remote_ssh import build_probe_stdin_payload, decode_probe_stdout
from agent_voice_input.session_ctx import SessionTracker


def _mk_trusted_runtime_dir(root: Path, name: str = "rt") -> Path:
    rt = root / name
    sdir = rt / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    os.chmod(rt, 0o700)
    os.chmod(sdir, 0o700)
    return rt


def _write_trusted_reg(
    rt_dir: Path,
    cli: str,
    sid: str,
    rec: dict[str, object],
) -> Path:
    sdir = rt_dir / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    os.chmod(rt_dir, 0o700)
    os.chmod(sdir, 0o700)
    rf = sdir / f"{cli}-{sid[:8].lower()}.json"
    rf.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    os.chmod(rf, 0o600)
    return rf


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    comm: str = "agy",
    ppid: int = 1,
    cwd: str = "",
    cmdline: list[str] | tuple[str, ...] = (),
    fds: dict[str, str] | None = None,
) -> Path:
    pdir = proc_root / str(pid)
    (pdir / "fd").mkdir(parents=True, exist_ok=True)
    stat_line = f"{pid} ({comm}) S {ppid} {pid} {pid} 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n"
    (pdir / "stat").write_text(stat_line, encoding="utf-8")
    (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    eff_cmd = list(cmdline) if cmdline else [comm]
    (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in eff_cmd) + b"\x00")
    if cwd:
        os.symlink(cwd, pdir / "cwd")
    for fd_k, target in (fds or {}).items():
        os.symlink(target, pdir / "fd" / str(fd_k))
    return pdir


def _write_agy_session(
    home: Path,
    cid: str,
    cwd: str,
    turns: list[tuple[str, str]] | None = None,
    *,
    create_lock: bool = True,
    create_transcript: bool = True,
    compact_only: bool = False,
    subagent: bool = False,
    mtime: float | None = None,
) -> tuple[Path, Path]:
    pdir = home / ".gemini" / "antigravity-cli" / "presence"
    pdir.mkdir(parents=True, exist_ok=True)
    lock_f = pdir / f"{cid}.lock"
    if create_lock:
        lock_f.write_text("", encoding="utf-8")
        if mtime is not None:
            os.utime(lock_f, (mtime, mtime))
    logs = home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
    tf_name = "transcript.jsonl" if compact_only else "transcript_full.jsonl"
    tf = logs / tf_name
    if create_transcript:
        logs.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if subagent:
            lines.append(
                json.dumps(
                    {
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "content": "[Message] timestamp=2026-12-12T00:00:00Z sender=parent <subagent_reminder>",
                    }
                )
            )
        for idx, (role, text) in enumerate(turns or []):
            if role == "user":
                pfx = f"<user_information>\nCommand Working Directory: {cwd}\n</user_information>\n" if idx == 0 else ""
                lines.append(
                    json.dumps(
                        {
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": f"{pfx}<USER_REQUEST>{text}</USER_REQUEST>",
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                lines.append(
                    json.dumps(
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": text},
                        ensure_ascii=False,
                    )
                )
        tf.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        if mtime is not None:
            os.utime(tf, (mtime, mtime))
    return tf, lock_f


def _write_codex_session(home: Path, sid: str, cwd: str, turns: list[tuple[str, str]]) -> Path:
    sdir = home / ".codex" / "sessions" / "2026" / "12" / "12"
    sdir.mkdir(parents=True, exist_ok=True)
    jf = sdir / f"rollout-2026-12-12T10-00-00-{sid}.jsonl"
    lines = [
        json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": cwd}})
    ]
    for role, text in turns:
        itype = "UserMessage" if role == "user" else "AgentMessage"
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": itype, "content": [{"type": "text", "text": text}]},
                    },
                }
            )
        )
    jf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return jf


@contextlib.contextmanager
def _hold_exclusive_flock(path: Path):
    import fcntl

    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class TestInspectRemoteAgyLock(unittest.TestCase):
    def test_valid_duplicate_fds_and_no_flock_on_proc_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proc_root = root / "proc"
            proj = root / "proj"
            proj.mkdir()
            cid = "aaaa1111-1111-4111-8111-111111111111"
            _, lock_f = _write_agy_session(home, cid, str(proj), [("user", "hi")])
            _write_fake_proc(
                proc_root,
                100,
                comm="agy",
                cwd=str(proj),
                fds={"4": str(lock_f), "9": str(lock_f)},
            )
            with patch.object(_remote_probe, "_is_flock_held", side_effect=AssertionError("must not call flock")):
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 100), "valid")

    def test_symlinked_dot_gemini_both_logical_and_real_fd_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_gemini = root / "real_gemini"
            real_gemini.mkdir()
            home = root / "home"
            home.mkdir()
            os.symlink(str(real_gemini), home / ".gemini")
            proc_root = root / "proc"
            proj = root / "proj"
            proj.mkdir()
            cid = "bbbb2222-2222-4222-8222-222222222222"
            _, lock_f = _write_agy_session(home, cid, str(proj), [("user", "symlinked home")])
            real_lock = os.path.realpath(lock_f)
            _write_fake_proc(proc_root, 101, comm="agy", cwd=str(proj), fds={"5": str(lock_f)})
            _write_fake_proc(proc_root, 102, comm="agy", cwd=str(proj), fds={"5": real_lock})
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 101), "valid")
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 102), "valid")

    def test_pre_reject_structural_symlinks_subagent_and_io_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proc_root = root / "proc"
            proc_root.mkdir()
            proj = root / "proj"
            proj.mkdir()

            # Bad CIDs and bad owner_pid types
            for bad_cid in ("", "bad\x00cid", "../escape", "a/b", "a\\b", ".", ".."):
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, bad_cid, 100), "invalid")
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, "aaaa1111", True), "invalid")
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, "aaaa1111", -5), "invalid")

            # Retired subagent with NO lock file MUST be "invalid", never "lock_released"
            sub_cid = "cccc3333-3333-4333-8333-333333333333"
            _write_agy_session(home, sub_cid, str(proj), [("user", "noise")], create_lock=False, subagent=True)
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, sub_cid, 100), "invalid")

            # Transcript I/O error MUST be "invalid", never "lock_released"
            io_cid = "dddd4444-4444-4444-8444-444444444444"
            io_tf, _ = _write_agy_session(home, io_cid, str(proj), [("user", "hello")], create_lock=False)
            real_open = open

            def _fail_io_tf(path, *args, **kwargs):
                if os.path.realpath(str(path)) == os.path.realpath(str(io_tf)):
                    raise PermissionError(errno.EACCES, "denied", str(path))
                return real_open(path, *args, **kwargs)

            with patch("builtins.open", side_effect=_fail_io_tf):
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, io_cid, 100), "invalid")

            # Dangling lock symlink, escaping lock symlink, masquerading same-dir lock symlink, dir lock
            pdir = home / ".gemini" / "antigravity-cli" / "presence"
            pdir.mkdir(parents=True, exist_ok=True)

            dangling = "eeee5555-5555-4555-8555-555555555555"
            os.symlink(str(root / "nonexistent.lock"), pdir / f"{dangling}.lock")
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, dangling, 100), "invalid")

            outside = root / "outside.lock"
            outside.write_text("", encoding="utf-8")
            escaping = "ffff6666-6666-4666-8666-666666666666"
            os.symlink(str(outside), pdir / f"{escaping}.lock")
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, escaping, 100), "invalid")

            real_b = "1111aaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            (pdir / f"{real_b}.lock").write_text("", encoding="utf-8")
            masq = "2222bbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            os.symlink(str(pdir / f"{real_b}.lock"), pdir / f"{masq}.lock")
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, masq, 100), "invalid")

            dir_cid = "3333cccc-cccc-4ccc-8ccc-cccccccccccc"
            (pdir / f"{dir_cid}.lock").mkdir()
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, dir_cid, 100), "invalid")

            # Dangling transcript symlink MUST be "invalid"
            dt_cid = "4444dddd-dddd-4ddd-8ddd-dddddddddddd"
            dt_logs = home / ".gemini" / "antigravity-cli" / "brain" / dt_cid / ".system_generated" / "logs"
            dt_logs.mkdir(parents=True, exist_ok=True)
            os.symlink(str(root / "missing.jsonl"), dt_logs / "transcript_full.jsonl")
            (pdir / f"{dt_cid}.lock").write_text("", encoding="utf-8")
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, dt_cid, 100), "invalid")

    def test_brain_sid_symlink_cross_session_blocked_while_brain_root_symlink_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid_a = "aaaa1414-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbb2525-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            tf_b, _ = _write_agy_session(home, cid_b, str(proj), [("user", "SECRET_B")], create_lock=False)
            pdir = home / ".gemini" / "antigravity-cli" / "presence"
            pdir.mkdir(parents=True, exist_ok=True)
            lock_a = pdir / f"{cid_a}.lock"
            lock_a.write_text("", encoding="utf-8")
            brain_root = home / ".gemini" / "antigravity-cli" / "brain"
            # 1. brain/A -> brain/B symlink MUST be rejected everywhere (lock, registry, /proc)
            os.symlink(str(brain_root / cid_b), brain_root / cid_a)
            _write_fake_proc(proc_root, 150, comm="agy", cwd=str(proj), fds={"5": str(lock_a)})
            self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_a), (False, ""))
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid_a, 150), "invalid")
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 150, "jsonl_path": str(tf_b), "cwd": str(proj)},
            )
            env = {
                "HOME": str(home),
                "AVI_REMOTE_PROC_ROOT": str(proc_root),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AVI_DISABLE_TMUX_PROBE": "1",
            }
            with patch.object(_remote_probe, "_candidate_runtime_dirs", return_value=[rt]):
                r_reg = _remote_probe.run_probe(
                    {"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True},
                    env=env,
                    home_dir=home,
                    proc_root=proc_root,
                )
                self.assertFalse(r_reg["ok"])
                # Even without registry, /proc scan MUST NOT read B's transcript under session_id=A
                r_proc = _remote_probe.run_probe(
                    {"v": 2, "title": "agy", "cwd_hint": str(proj)},
                    env=env,
                    home_dir=home,
                    proc_root=proc_root,
                )
                self.assertNotEqual(r_proc.get("session_id"), cid_a)

            # 2. Real brain/A with logs or transcript_full.jsonl symlinked into brain/B -> rejected
            (brain_root / cid_a).unlink()
            logs_a = brain_root / cid_a / ".system_generated" / "logs"
            logs_a.mkdir(parents=True)
            comp_a = logs_a / "transcript.jsonl"
            comp_a.write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>A</USER_REQUEST>"}) + "\n",
                encoding="utf-8",
            )
            os.symlink(str(tf_b), logs_a / "transcript_full.jsonl")
            self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_a), (False, ""))
            # Defense-in-depth in run_probe final recheck: never upgrade compact A to symlinked full B
            fake_hit = {
                "cli": "agy",
                "session_id": cid_a,
                "jsonl_path": str(comp_a),
                "cwd": str(proj),
                "matched_by": "remote_registry",
                "pts_mtime": 1.0,
                "jsonl_mtime": 1.0,
                "thread_name": "",
            }
            with patch.object(_remote_probe, "_resolve_remote_session", return_value=(fake_hit, "")):
                r_recheck = _remote_probe.run_probe(
                    {"v": 2, "token": cid_a[:8]}, env=env, home_dir=home, proc_root=proc_root
                )
                self.assertTrue(r_recheck["ok"])
                self.assertEqual(r_recheck["turns"], [])
                self.assertTrue(r_recheck.get("transcript_incomplete"))

            # 3. Positive regression: symlinked brain/ root with real non-symlink brain/<cid> MUST pass
            home2 = root / "home2"
            real_brain = root / "real_brain"
            real_brain.mkdir()
            (home2 / ".gemini" / "antigravity-cli").mkdir(parents=True)
            os.symlink(str(real_brain), home2 / ".gemini" / "antigravity-cli" / "brain")
            cid_ok = "cccc3636-cccc-4ccc-8ccc-cccccccccccc"
            _, lock_ok = _write_agy_session(home2, cid_ok, str(proj), [("user", "ROOT_SYMLINK_OK")])
            _write_fake_proc(proc_root, 151, comm="agy", cwd=str(proj), fds={"5": str(lock_ok)})
            ok_tp, safe_tp = _remote_probe._validate_remote_agy_transcript(home2, cid_ok)
            self.assertTrue(ok_tp)
            self.assertTrue(safe_tp.endswith("transcript_full.jsonl"))
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home2, proc_root, cid_ok, 151), "valid")

    def test_cold_start_prior_rejects_brain_sid_and_inner_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj_x = root / "proj_x"
            proj_y = root / "proj_y"
            proj_x.mkdir()
            proj_y.mkdir()

            cid_z = "11110001-1111-4111-8111-111111111111"
            cid_a = "aaaa0002-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbb0003-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            cid_c = "cccc0004-cccc-4ccc-8ccc-cccccccccccc"
            cid_d = "dddd0005-dddd-4ddd-8ddd-dddddddddddd"

            # Active zero-turn session Z in workspace X
            now_ts = time.time()
            _, lock_z = _write_agy_session(home, cid_z, str(proj_x), create_transcript=False, mtime=now_ts)
            _write_fake_proc(proc_root, 155, comm="agy", cwd=str(proj_x), fds={"5": str(lock_z)})
            _write_trusted_reg(
                rt,
                "agy",
                cid_z,
                {"cli": "agy", "session_id": cid_z, "agent_pid": 155, "jsonl_path": "", "cwd": str(proj_x)},
            )

            # Session B belongs to workspace Y, > 1,000 chars, newer than C, and has NO in-transcript cwd
            brain_root = home / ".gemini" / "antigravity-cli" / "brain"
            logs_b = brain_root / cid_b / ".system_generated" / "logs"
            logs_b.mkdir(parents=True, exist_ok=True)
            tf_b = logs_b / "transcript_full.jsonl"
            b_body = "B_PRIVATE_MARKER BPrivateHotword " + ("alpha beta gamma " * 80)
            tf_b.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT",
                                "type": "USER_INPUT",
                                "content": f"<USER_REQUEST>{b_body}</USER_REQUEST>",
                            }
                        ),
                        json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "BPrivateReply " * 30}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(tf_b, (now_ts - 10.0, now_ts - 10.0))

            # Malicious/broken symlink 1: brain/A -> brain/B
            os.symlink(str(brain_root / cid_b), brain_root / cid_a)
            # Malicious/broken symlink 2: real brain/D with inner transcript_full.jsonl -> brain/B/...
            logs_d = brain_root / cid_d / ".system_generated" / "logs"
            logs_d.mkdir(parents=True, exist_ok=True)
            os.symlink(str(tf_b), logs_d / "transcript_full.jsonl")

            # Positive control: legitimate prior session C in workspace X (> 1,000 chars, slightly older than B)
            c_body = "C_VALID_PRIOR_MARKER CValidHotword " + ("delta epsilon zeta " * 70)
            _write_agy_session(
                home,
                cid_c,
                str(proj_x),
                [("user", c_body), ("assistant", "CValidReply " * 25)],
                create_lock=False,
                mtime=now_ts - 20.0,
            )

            # Populate conversation_summaries.db: A and D registered under X, B under Y, C under X
            proj_x_uri = Path(os.path.realpath(proj_x)).as_uri()
            proj_y_uri = Path(os.path.realpath(proj_y)).as_uri()
            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "CREATE TABLE conversation_summaries ("
                    "conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                    "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
                )
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, '', 0, 'CORTEX_TRAJECTORY_SOURCE_CLI', '')",
                    [
                        (cid_a, json.dumps([proj_x_uri])),
                        (cid_d, json.dumps([proj_x_uri])),
                        (cid_b, json.dumps([proj_y_uri])),
                        (cid_c, json.dumps([proj_x_uri])),
                    ],
                )
                conn.commit()
            finally:
                conn.close()

            self.assertEqual(_remote_probe._resolve_agy_prior_transcript(home, cid_a), "")
            self.assertEqual(_remote_probe._resolve_agy_prior_transcript(home, cid_d), "")
            self.assertTrue(_remote_probe._resolve_agy_prior_transcript(home, cid_c).endswith("transcript_full.jsonl"))

            env = {
                "HOME": str(home),
                "AVI_REMOTE_PROC_ROOT": str(proc_root),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AVI_DISABLE_TMUX_PROBE": "1",
            }
            with patch.object(_remote_probe, "_candidate_runtime_dirs", return_value=[rt]):
                resp = _remote_probe.run_probe(
                    {"v": 2, "token": cid_z[:8], "cli": "agy", "explicit_cli": True},
                    env=env,
                    home_dir=home,
                    proc_root=proc_root,
                )
            self.assertTrue(resp["ok"])
            self.assertEqual((resp["session_id"], resp["matched_by"], resp["turns"]), (cid_z, "remote_registry", []))
            self.assertEqual(resp.get("prior_scan_status"), "complete")
            prior_blob = "\n".join(str(t[1]) for t in resp.get("prior_turns", []))
            prior_hw = " ".join(str(w) for w in resp.get("prior_hotwords", []))
            self.assertIn("C_VALID_PRIOR_MARKER", prior_blob)
            self.assertNotIn("B_PRIVATE_MARKER", prior_blob)
            self.assertNotIn("BPrivateHotword", prior_hw)
            self.assertNotIn("BPrivateReply", prior_blob)

    def test_transcript_stat_error_classification_dir_bad_symlink_loop_and_eacces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()

            # 1. Genuinely missing brain/<cid> -> allowed (True, "")
            cid_miss = "11110000-1111-4111-8111-111111111111"
            self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_miss), (True, ""))

            # 2. transcript_full.jsonl is a directory -> rejected (False, "")
            cid_dir = "22220000-2222-4222-8222-222222222222"
            logs_dir = home / ".gemini" / "antigravity-cli" / "brain" / cid_dir / ".system_generated" / "logs"
            (logs_dir / "transcript_full.jsonl").mkdir(parents=True)
            self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_dir), (False, ""))

            # 3. transcript.jsonl is a directory -> rejected (False, "")
            cid_cdir = "33330000-3333-4333-8333-333333333333"
            logs_cdir = home / ".gemini" / "antigravity-cli" / "brain" / cid_cdir / ".system_generated" / "logs"
            (logs_cdir / "transcript.jsonl").mkdir(parents=True)
            self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_cdir), (False, ""))

            # 4. Intermediate logs is a dangling symlink -> rejected (False, "")
            cid_dang = "44440000-4444-4444-8444-444444444444"
            sg_dang = home / ".gemini" / "antigravity-cli" / "brain" / cid_dang / ".system_generated"
            sg_dang.mkdir(parents=True)
            os.symlink(str(root / "no_such_logs"), sg_dang / "logs")
            self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_dang), (False, ""))

            # 5. Intermediate logs is a circular symlink -> rejected (False, "")
            cid_loop = "55550000-5555-4555-8555-555555555555"
            sg_loop = home / ".gemini" / "antigravity-cli" / "brain" / cid_loop / ".system_generated"
            sg_loop.mkdir(parents=True)
            os.symlink(str(sg_loop / "logs"), sg_loop / "logs")
            self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_loop), (False, ""))

            # 6. transcript_full.jsonl is a bad symlink while transcript.jsonl is valid -> MUST NOT bypass
            cid_half = "66660000-6666-4666-8666-666666666666"
            comp_half, _ = _write_agy_session(home, cid_half, str(proj), [("user", "compact")], compact_only=True)
            os.symlink(str(root / "missing_full.jsonl"), comp_half.with_name("transcript_full.jsonl"))
            self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_half), (False, ""))

            # 7. raw_p through a dangling symlink intermediate directory -> rejected (False, "")
            cid_raw = "77770000-7777-4777-8777-777777777777"
            brain_raw = home / ".gemini" / "antigravity-cli" / "brain" / cid_raw
            brain_raw.mkdir(parents=True)
            os.symlink(str(root / "missing_sub"), brain_raw / "bad_link")
            self.assertEqual(
                _remote_probe._validate_remote_agy_transcript(home, cid_raw, str(brain_raw / "bad_link" / "t.jsonl")),
                (False, ""),
            )

            # 8. EACCES during lstat on transcript_full.jsonl -> gracefully rejected (never raises, never 0-turn)
            cid_perm = "88880000-8888-4888-8888-888888888888"
            tf_perm, lock_perm = _write_agy_session(home, cid_perm, str(proj), [("user", "secret")])
            _write_fake_proc(proc_root, 160, comm="agy", cwd=str(proj), fds={"5": str(lock_perm)})
            _write_trusted_reg(
                rt,
                "agy",
                cid_perm,
                {"cli": "agy", "session_id": cid_perm, "agent_pid": 160, "jsonl_path": str(tf_perm), "cwd": str(proj)},
            )
            real_lstat = os.lstat
            tf_perm_targets = {str(tf_perm), os.path.realpath(tf_perm)}

            def _lstat_eacces(p, *a, **kw):
                if os.fspath(p) in tf_perm_targets:
                    raise PermissionError(errno.EACCES, "denied", os.fspath(p))
                return real_lstat(p, *a, **kw)

            env = {
                "HOME": str(home),
                "AVI_REMOTE_PROC_ROOT": str(proc_root),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AVI_DISABLE_TMUX_PROBE": "1",
            }
            with patch("os.lstat", side_effect=_lstat_eacces), patch.object(
                _remote_probe, "_candidate_runtime_dirs", return_value=[rt]
            ):
                self.assertEqual(_remote_probe._validate_remote_agy_transcript(home, cid_perm), (False, ""))
                r_perm = _remote_probe.run_probe(
                    {"v": 2, "token": cid_perm[:8], "cli": "agy", "explicit_cli": True},
                    env=env,
                    home_dir=home,
                    proc_root=proc_root,
                )
                self.assertFalse(r_perm["ok"])
                self.assertEqual(r_perm["reason"], "not_found")

    def test_proc_fd_errors_deleted_fd_and_nonproc_flock_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proc_root = root / "proc"
            proj = root / "proj"
            proj.mkdir()
            cid = "5555eeee-eeee-4eee-8eee-eeeeeeeeeeee"
            _, lock_f = _write_agy_session(home, cid, str(proj), [("user", "turn")])

            # Deleted FD link -> lock_released
            _write_fake_proc(
                proc_root,
                201,
                comm="agy",
                cwd=str(proj),
                fds={"7": f"{lock_f} (deleted)"},
            )
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 201), "lock_released")

            # Outside /presence/ FD link -> lock_released
            evil_lock = root / "evil" / "presence" / f"{cid}.lock"
            evil_lock.parent.mkdir(parents=True, exist_ok=True)
            evil_lock.write_text("", encoding="utf-8")
            _write_fake_proc(proc_root, 202, comm="agy", cwd=str(proj), fds={"7": str(evil_lock)})
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 202), "lock_released")

            # Exited PID and non-agy PID -> lock_released
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 999), "lock_released")
            _write_fake_proc(proc_root, 203, comm="agy", cmdline=["agy", "acp"], cwd=str(proj), fds={"7": str(lock_f)})
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 203), "lock_released")

            # os.listdir(/proc/<pid>/fd) FileNotFoundError -> lock_released; PermissionError -> owner_unverified
            _write_fake_proc(proc_root, 204, comm="agy", cwd=str(proj), fds={"7": str(lock_f)})
            real_listdir = os.listdir
            fd_dir_204 = proc_root / "204" / "fd"

            def _listdir_enoent(p):
                if Path(p) == fd_dir_204:
                    raise FileNotFoundError(errno.ENOENT, "gone", str(p))
                return real_listdir(p)

            def _listdir_eacces(p):
                if Path(p) == fd_dir_204:
                    raise PermissionError(errno.EACCES, "denied", str(p))
                return real_listdir(p)

            with patch("os.listdir", side_effect=_listdir_enoent):
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 204), "lock_released")
            with patch("os.listdir", side_effect=_listdir_eacces):
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 204), "owner_unverified")

            # Individual fd readlink PermissionError -> owner_unverified; FileNotFoundError -> lock_released
            _write_fake_proc(proc_root, 205, comm="agy", cwd=str(proj), fds={"3": "/dev/null"})
            real_readlink = os.readlink
            fd3_205 = proc_root / "205" / "fd" / "3"

            def _readlink_eacces(p):
                if Path(p) == fd3_205:
                    raise PermissionError(errno.EACCES, "denied", str(p))
                return real_readlink(p)

            def _readlink_enoent(p):
                if Path(p) == fd3_205:
                    raise FileNotFoundError(errno.ENOENT, "gone", str(p))
                return real_readlink(p)

            with patch("os.readlink", side_effect=_readlink_eacces):
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 205), "owner_unverified")
            with patch("os.readlink", side_effect=_readlink_enoent):
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 205), "lock_released")

            # owner_pid == 0 and non-/proc fallback to _is_flock_held
            missing_proc = root / "no_proc"
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 0), "lock_released")
            self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, missing_proc, cid, 204), "lock_released")
            with _hold_exclusive_flock(lock_f):
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, proc_root, cid, 0), "valid")
                self.assertEqual(_remote_probe._inspect_remote_agy_lock(home, missing_proc, cid, 204), "valid")


class TestLocalVsRemoteAgyLockSymmetry(unittest.TestCase):
    def test_local_and_remote_match_on_same_mock_proc_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_gemini = root / "real_gemini"
            real_gemini.mkdir()
            home = root / "home"
            home.mkdir()
            os.symlink(str(real_gemini), home / ".gemini")
            proc_root = root / "proc"
            proj = root / "proj"
            proj.mkdir()

            cid_a = "aaaa1000-1000-4000-8000-000000000001"
            cid_b = "bbbb2000-2000-4000-8000-000000000002"
            cid_sub = "cccc3000-3000-4000-8000-000000000003"
            cid_nolock = "dddd4000-4000-4000-8000-000000000004"
            cid_dangling = "eeee5000-5000-4000-8000-000000000005"

            _, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "A")])
            _, lock_b = _write_agy_session(home, cid_b, str(proj), [("user", "B")])
            _write_agy_session(home, cid_sub, str(proj), [("user", "sub")], create_lock=False, subagent=True)
            _write_agy_session(home, cid_nolock, str(proj), [("user", "nolock")], create_lock=False)
            os.symlink(
                str(root / "gone.lock"),
                home / ".gemini" / "antigravity-cli" / "presence" / f"{cid_dangling}.lock",
            )

            _write_fake_proc(proc_root, 301, comm="agy", cwd=str(proj), fds={"5": str(lock_a)})
            _write_fake_proc(proc_root, 302, comm="agy", cwd=str(proj), fds={"5": str(lock_b)})
            _write_fake_proc(proc_root, 303, comm="agy", cwd=str(proj), fds={})
            _write_fake_proc(proc_root, 304, comm="agy", cwd=str(proj), fds={"5": f"{lock_a} (deleted)"})
            _write_fake_proc(proc_root, 305, comm="bash", cwd=str(proj), fds={"5": str(lock_a)})

            cases = [
                ("valid_symlinked_gemini", cid_a, 301, "valid"),
                ("switched_a_to_b", cid_a, 302, "lock_released"),
                ("zero_locks", cid_a, 303, "lock_released"),
                ("deleted_fd", cid_a, 304, "lock_released"),
                ("non_agy_pid", cid_a, 305, "lock_released"),
                ("exited_pid", cid_a, 999, "lock_released"),
                ("missing_lock", cid_nolock, 301, "lock_released"),
                ("subagent_no_lock", cid_sub, 301, "invalid"),
                ("dangling_lock_symlink", cid_dangling, 301, "invalid"),
                ("malformed_cid", "bad\x00cid", 301, "invalid"),
            ]
            with patch.object(session_discovery, "_effective_is_wsl", return_value=False):
                for label, cid, pid, expected in cases:
                    with self.subTest(case=label):
                        local_st = session_discovery._inspect_agy_root_meta(
                            cid, home, proc_root, owner_pid=pid
                        )[0]
                        remote_st = _remote_probe._inspect_remote_agy_lock(home, proc_root, cid, pid)
                        self.assertEqual(local_st, expected)
                        self.assertEqual(remote_st, expected)

                # PermissionError on /proc/<pid>/fd -> both owner_unverified
                real_listdir = os.listdir
                fd_dir_301 = proc_root / "301" / "fd"

                def _deny_fd(p):
                    if Path(p) == fd_dir_301:
                        raise PermissionError(errno.EACCES, "denied", str(p))
                    return real_listdir(p)

                with patch("os.listdir", side_effect=_deny_fd):
                    local_st = session_discovery._inspect_agy_root_meta(
                        cid_a, home, proc_root, owner_pid=301
                    )[0]
                    remote_st = _remote_probe._inspect_remote_agy_lock(home, proc_root, cid_a, 301)
                    self.assertEqual(local_st, "owner_unverified")
                    self.assertEqual(remote_st, "owner_unverified")

                # Non-/proc with owner_pid == 0: unlocked vs real flock held
                missing_proc = root / "no_proc"
                self.assertEqual(
                    session_discovery._inspect_agy_root_meta(cid_a, home, missing_proc, owner_pid=0)[0],
                    "lock_released",
                )
                self.assertEqual(
                    _remote_probe._inspect_remote_agy_lock(home, missing_proc, cid_a, 0),
                    "lock_released",
                )
                with _hold_exclusive_flock(lock_a):
                    self.assertEqual(
                        session_discovery._inspect_agy_root_meta(cid_a, home, missing_proc, owner_pid=0)[0],
                        "valid",
                    )
                    self.assertEqual(
                        _remote_probe._inspect_remote_agy_lock(home, missing_proc, cid_a, 0),
                        "valid",
                    )


class TestRemoteNonTmuxAgyRegistryLock(unittest.TestCase):
    def _run_probe(
        self,
        req: dict[str, object],
        *,
        home: Path,
        proc_root: Path,
        rt_dir: Path,
    ) -> dict[str, object]:
        env = {
            "HOME": str(home),
            "AVI_REMOTE_PROC_ROOT": str(proc_root),
            "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
            "AVI_DISABLE_TMUX_PROBE": "1",
        }
        with patch.object(_remote_probe, "_candidate_runtime_dirs", return_value=[rt_dir]):
            return _remote_probe.run_probe(req, env=env, home_dir=home, proc_root=proc_root)

    def test_valid_registry_prefers_full_transcript_and_supports_legacy_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid = "a1b2c3d4-1111-4111-8111-111111111111"
            comp_tf, lock_f = _write_agy_session(
                home, cid, str(proj), [("user", "compact only")], compact_only=True, mtime=100.0
            )
            full_tf, _ = _write_agy_session(
                home, cid, str(proj), [("user", "full transcript wins")], compact_only=False, mtime=200.0
            )
            _write_fake_proc(proc_root, 401, comm="agy", cwd=str(proj), fds={"6": str(lock_f)})
            _write_trusted_reg(
                rt,
                "agy",
                cid,
                {
                    "cli": "agy",
                    "session_id": cid,
                    "pid": 401,
                    "transcript_path": str(comp_tf),
                    "cwd": str(proj),
                    "updated_at": 200.0,
                },
            )
            for tok in (cid[:6], cid[:7], cid[:8], cid):
                with self.subTest(token=tok):
                    resp = self._run_probe(
                        {"v": 2, "token": tok, "cli": "agy", "explicit_cli": True},
                        home=home,
                        proc_root=proc_root,
                        rt_dir=rt,
                    )
                    self.assertTrue(resp["ok"])
                    self.assertEqual(resp["session_id"], cid)
                    self.assertEqual(resp["matched_by"], "remote_registry")
                    self.assertEqual(resp["turns"], [["user", "full transcript wins"]])
            self.assertTrue(full_tf.is_file())

    def test_same_pid_resume_and_cross_window_q_holding_a_blocked_at_step1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid_a = "aaaa1111-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbb2222-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            tf_a, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "OLD_A")])
            _, lock_b = _write_agy_session(home, cid_b, str(proj), [("user", "NEW_B")])

            # P (pid=100) switched A -> B; Q (pid=200) holds A + real flock!
            _write_fake_proc(proc_root, 100, comm="agy", cwd=str(proj), fds={"5": str(lock_b)})
            _write_fake_proc(proc_root, 200, comm="agy", cwd=str(proj), fds={"5": str(lock_a)})
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 100, "jsonl_path": str(tf_a), "cwd": str(proj)},
            )
            with _hold_exclusive_flock(lock_a):
                # Explicit agy: must short-circuit before Step 2 /proc and Step 3 _is_flock_held
                with patch.object(
                    _remote_probe, "_scan_proc_candidates", side_effect=AssertionError("Step 2 bypassed")
                ), patch.object(
                    _remote_probe, "_is_flock_held", side_effect=AssertionError("Step 3 bypassed")
                ):
                    r_exp = self._run_probe(
                        {"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True},
                        home=home,
                        proc_root=proc_root,
                        rt_dir=rt,
                    )
                    self.assertFalse(r_exp["ok"])
                    self.assertEqual(r_exp["reason"], "not_found")

                # Implicit CLI (title [#A8]): still blocks agy in Step 2 & Step 3
                r_imp = self._run_probe(
                    {"v": 2, "title": f"agy [#{cid_a[:8]}]"},
                    home=home,
                    proc_root=proc_root,
                    rt_dir=rt,
                )
                self.assertFalse(r_imp["ok"])
                self.assertEqual(r_imp["reason"], "not_found")

    def test_owner_unverified_and_malformed_pid_never_bypass_to_flock_or_proc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid_a = "aaaa3333-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            tf_a, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "OLD_A")])
            _write_fake_proc(proc_root, 100, comm="agy", cwd=str(proj), fds={"5": str(lock_a)})
            _write_fake_proc(proc_root, 200, comm="agy", cwd=str(proj), fds={"5": str(lock_a)})
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 100, "jsonl_path": str(tf_a), "cwd": str(proj)},
            )
            real_listdir = os.listdir
            fd_100 = proc_root / "100" / "fd"

            def _deny_100(p):
                if Path(p) == fd_100:
                    raise PermissionError(errno.EACCES, "denied", str(p))
                return real_listdir(p)

            with _hold_exclusive_flock(lock_a):
                with patch("os.listdir", side_effect=_deny_100):
                    r = self._run_probe(
                        {"v": 2, "title": f"agy [#{cid_a[:8]}]"},
                        home=home,
                        proc_root=proc_root,
                        rt_dir=rt,
                    )
                    self.assertFalse(r["ok"])
                    self.assertEqual(r["reason"], "not_found")

                # Malformed agent_pid (bool True / negative / non-numeric / non-ASCII digit) must fail closed
                for bad_pid in (True, -1, "not-a-pid", "\u00b2"):
                    with self.subTest(agent_pid=bad_pid):
                        self.assertEqual(_remote_probe._parse_remote_record_pid_checked({"agent_pid": bad_pid}), (0, True))
                        _write_trusted_reg(
                            rt,
                            "agy",
                            cid_a,
                            {
                                "cli": "agy",
                                "session_id": cid_a,
                                "agent_pid": bad_pid,
                                "jsonl_path": str(tf_a),
                                "cwd": str(proj),
                            },
                        )
                        r_bad = self._run_probe(
                            {"v": 2, "title": f"agy [#{cid_a[:8]}]"},
                            home=home,
                            proc_root=proc_root,
                            rt_dir=rt,
                        )
                        self.assertFalse(r_bad["ok"])
                        self.assertEqual(r_bad["reason"], "not_found")

    def test_multi_runtime_dir_order_independence_dead_vs_live_and_mixed_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt1 = _mk_trusted_runtime_dir(root, "rt1")
            rt2 = _mk_trusted_runtime_dir(root, "rt2")
            proj = root / "proj"
            proj.mkdir()
            q_cwd = proj / "q_win"
            q_cwd.mkdir()

            cid_a = "abcd1234-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbb9999-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            tf_a, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "A")])
            tf_b, lock_b = _write_agy_session(home, cid_b, str(proj), [("user", "B")])

            # Live P=100 released A (rt1); Live Q=200 validly holds A AND has verified registry (rt2)
            _write_fake_proc(proc_root, 100, comm="agy", cwd=str(proj), fds={"5": str(lock_b)})
            _write_fake_proc(proc_root, 200, comm="agy", cwd=str(q_cwd), fds={"5": str(lock_a)})
            _write_trusted_reg(
                rt1, "agy", cid_a, {"cli": "agy", "session_id": cid_a, "agent_pid": 100, "jsonl_path": str(tf_a)}
            )
            _write_trusted_reg(
                rt2,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 200, "jsonl_path": str(tf_a), "cwd": str(q_cwd)},
            )

            # Valid registry hit Q beats P's negative evidence in BOTH directory orders (P2-1)
            for dirs in ((rt1, rt2), (rt2, rt1)):
                hit = _remote_probe._lookup_by_token(cid_a[:8], "agy", False, home, proc_root, dirs, {})
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual((hit["cli"], hit["session_id"], hit["matched_by"]), ("agy", cid_a, "remote_registry"))
                self.assertEqual(hit["cwd"], str(q_cwd))

            # Without a valid registry hit for Q (rt2 has dead PID 999, rt1 has live P=100 released A),
            # Q in /proc + real flock MUST NOT be rescued by Step 2/3 in EITHER directory order!
            _write_trusted_reg(
                rt2, "agy", cid_a, {"cli": "agy", "session_id": cid_a, "agent_pid": 999, "jsonl_path": str(tf_a)}
            )
            with _hold_exclusive_flock(lock_a):
                for dirs in ((rt1, rt2), (rt2, rt1)):
                    hit = _remote_probe._lookup_by_token(cid_a[:8], "agy", False, home, proc_root, dirs, {})
                    self.assertIsNone(hit)

            # If rt1 holds a DEAD pid (999) while rt2 holds live registered Q=200, Q wins in BOTH orders
            _write_trusted_reg(
                rt1, "agy", cid_a, {"cli": "agy", "session_id": cid_a, "agent_pid": 999, "jsonl_path": str(tf_a)}
            )
            _write_trusted_reg(
                rt2,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 200, "jsonl_path": str(tf_a), "cwd": str(q_cwd)},
            )
            for dirs in ((rt1, rt2), (rt2, rt1)):
                hit = _remote_probe._lookup_by_token(cid_a[:8], "agy", False, home, proc_root, dirs, {})
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit["session_id"], cid_a)

            # Prefix collision: valid codex + stale live agy -> codex still wins when implicit CLI
            cx_sid = "abcd1234-cccc-4ccc-8ccc-cccccccccccc"
            cx_jf = _write_codex_session(home, cx_sid, str(proj), [("user", "codex wins")])
            _write_fake_proc(proc_root, 300, comm="codex", cwd=str(proj), fds={"6": str(cx_jf)})
            _write_trusted_reg(
                rt1, "agy", cid_a, {"cli": "agy", "session_id": cid_a, "agent_pid": 100, "jsonl_path": str(tf_a)}
            )
            _write_trusted_reg(
                rt1, "codex", cx_sid, {"cli": "codex", "session_id": cx_sid, "agent_pid": 300, "jsonl_path": str(cx_jf)}
            )
            hit_cx = _remote_probe._lookup_by_token("abcd1234", None, False, home, proc_root, (rt1,), {})
            self.assertIsNotNone(hit_cx)
            assert hit_cx is not None
            self.assertEqual((hit_cx["cli"], hit_cx["session_id"]), ("codex", cx_sid))

            # Explicit codex unaffected by agy
            hit_cx_exp = _remote_probe._lookup_by_token("abcd1234", "codex", True, home, proc_root, (rt1,), {})
            self.assertIsNotNone(hit_cx_exp)
            assert hit_cx_exp is not None
            self.assertEqual(hit_cx_exp["cli"], "codex")

    def test_zero_turn_live_lock_compatible_and_wrong_sid_or_io_error_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid_a = "7777aaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "8888bbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            _, lock_a = _write_agy_session(home, cid_a, str(proj), create_transcript=False, mtime=500.0)
            tf_b, _ = _write_agy_session(home, cid_b, str(proj), [("user", "SECRET_B")], create_lock=False)
            _write_fake_proc(proc_root, 410, comm="agy", cwd=str(proj), fds={"5": str(lock_a)})

            # 1. Empty jsonl_path with live lock -> valid 0-turn session
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 410, "jsonl_path": "", "cwd": str(proj)},
            )
            r0 = self._run_probe(
                {"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
            )
            self.assertTrue(r0["ok"])
            self.assertEqual((r0["cli"], r0["session_id"]), ("agy", cid_a))
            self.assertEqual(r0["turns"], [])
            self.assertEqual(r0["etag"], "")

            # 2. Expected not-yet-created path under brain/<cid_a>/ -> valid 0-turn, then reads turns once created
            expected_tf_a = (
                home / ".gemini" / "antigravity-cli" / "brain" / cid_a / ".system_generated" / "logs" / "transcript_full.jsonl"
            )
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 410, "jsonl_path": str(expected_tf_a), "cwd": str(proj)},
            )
            r1 = self._run_probe(
                {"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["turns"], [])
            self.assertEqual(r1["etag"], "")

            # Now create transcript_full.jsonl for A -> next probe returns turns & non-empty etag
            _write_agy_session(home, cid_a, str(proj), [("user", "first real turn")], create_lock=False)
            r2 = self._run_probe(
                {"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["turns"], [["user", "first real turn"]])
            self.assertTrue(bool(r2["etag"]))

            # 3. Wrong-SID jsonl_path (A pointing to B's transcript, when A has no transcript) MUST be rejected
            expected_tf_a.unlink()
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 410, "jsonl_path": str(tf_b), "cwd": str(proj)},
            )
            r_wrong = self._run_probe(
                {"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
            )
            self.assertFalse(r_wrong["ok"])
            self.assertEqual(r_wrong["reason"], "not_found")

            # 4. Escaping non-existent jsonl_path MUST NOT degrade to 0-turn ""
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {
                    "cli": "agy",
                    "session_id": cid_a,
                    "agent_pid": 410,
                    "jsonl_path": str(root / "escape.jsonl"),
                    "cwd": str(proj),
                },
            )
            r_esc = self._run_probe(
                {"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
            )
            self.assertFalse(r_esc["ok"])
            self.assertEqual(r_esc["reason"], "not_found")

    def test_lightweight_hook_no_registry_still_hits_live_proc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid = "9999aaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            _, lock_f = _write_agy_session(home, cid, str(proj), [("user", "lightweight hook")])
            _write_fake_proc(proc_root, 420, comm="agy", cwd=str(proj), fds={"5": str(lock_f)})
            resp = self._run_probe(
                {"v": 2, "title": f"agy [#{cid[:8]}]"},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
            )
            self.assertTrue(resp["ok"])
            self.assertEqual((resp["cli"], resp["session_id"], resp["matched_by"]), ("agy", cid, "remote_title_token"))


class TestRemoteTmuxAgyEarlyReturnClosure(unittest.TestCase):
    def _run_tmux_probe(
        self,
        req: dict[str, object],
        *,
        home: Path,
        proc_root: Path,
        rt_dir: Path,
        pane: dict[str, object],
        rt_dirs: list[Path] | None = None,
    ) -> dict[str, object]:
        env = {
            "HOME": str(home),
            "AVI_REMOTE_PROC_ROOT": str(proc_root),
            "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
        }
        cand_dirs = [rt_dir] if rt_dirs is None else rt_dirs
        with patch.object(_remote_probe, "_probe_remote_tmux_active_pane", return_value=pane), patch.object(
            _remote_probe, "_candidate_runtime_dirs", return_value=cand_dirs
        ):
            return _remote_probe.run_probe(req, env=env, home_dir=home, proc_root=proc_root)

    def test_passthrough_token_blocks_pane_cands_early_return_when_p_released_and_q_holds_a(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid_a = "aaaa5555-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbb6666-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            tf_a, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "OLD_A")], mtime=900.0)
            _, lock_b = _write_agy_session(home, cid_b, str(proj), [("user", "NEW_B")], mtime=500.0)

            # Shell pane_pid=500 -> P=501 (released A, holds B) & Q=502 (holds A in SAME pane!)
            _write_fake_proc(proc_root, 500, comm="zsh", ppid=1, cwd=str(proj))
            _write_fake_proc(proc_root, 501, comm="agy", ppid=500, cwd=str(proj), fds={"5": str(lock_b)})
            _write_fake_proc(proc_root, 502, comm="agy", ppid=500, cwd=str(proj), fds={"5": str(lock_a)})
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {
                    "cli": "agy",
                    "session_id": cid_a,
                    "tmux_pane": "%1",
                    "agent_pid": 501,
                    "jsonl_path": str(tf_a),
                    "cwd": str(proj),
                },
            )
            pane = {"pane_id": "%1", "pane_pid": 500, "cwd": str(proj), "pane_title": f"agy [#{cid_a[:8]}]"}

            # 1. Passthrough raw_tok == p_tok == A8: MUST NOT early-return A from pane_cands -> workspace
            r_pt = self._run_tmux_probe(
                {"v": 2, "title": f"agy [#{cid_a[:8]}] [@box]"},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
                pane=pane,
            )
            self.assertTrue(r_pt["ok"])
            self.assertEqual((r_pt["cli"], r_pt["matched_by"]), ("workspace", "remote_cwd_only"))

            # 2. raw_tok == "", p_tok == A8, pane has BOTH A & B (even with A newer mtime): MUST NOT pick A or guess by mtime -> workspace
            r_both = self._run_tmux_probe(
                {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
                pane=pane,
            )
            self.assertTrue(r_both["ok"])
            self.assertEqual((r_both["cli"], r_both["matched_by"]), ("workspace", "remote_cwd_only"))

    def test_raw_tok_empty_lock_released_picks_unique_b_while_owner_unverified_and_multi_cands_degrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid_a = "aaaa7777-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbb8888-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            cid_c = "cccc9999-cccc-4ccc-8ccc-cccccccccccc"
            tf_a, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "OLD_A")], mtime=100.0)
            _, lock_b = _write_agy_session(home, cid_b, str(proj), [("user", "NEW_B")], mtime=200.0)
            _, lock_c = _write_agy_session(home, cid_c, str(proj), [("user", "COMP_C")], mtime=300.0)

            _write_fake_proc(proc_root, 600, comm="zsh", ppid=1, cwd=str(proj))
            _write_fake_proc(proc_root, 601, comm="agy", ppid=600, cwd=str(proj), fds={"5": str(lock_b)})
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {
                    "cli": "agy",
                    "session_id": cid_a,
                    "tmux_pane": "%1",
                    "agent_pid": 601,
                    "jsonl_path": str(tf_a),
                    "cwd": str(proj),
                },
            )
            pane = {"pane_id": "%1", "pane_pid": 600, "cwd": str(proj), "pane_title": f"agy [#{cid_a[:8]}]"}

            # 1. raw_tok == "", lock_released, pane has ONLY unique B -> hits B via remote_tmux_proc
            r_b = self._run_tmux_probe(
                {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
                pane=pane,
            )
            self.assertTrue(r_b["ok"])
            self.assertEqual((r_b["cli"], r_b["session_id"], r_b["matched_by"]), ("agy", cid_b, "remote_tmux_proc"))

            # 2. raw_tok == "", owner_unverified (PermissionError on P=601/fd) WITH another readable Q=609
            #    holding B so pane_cands IS non-empty ([B]): MUST degrade to workspace via hard-reject guard!
            _write_fake_proc(proc_root, 609, comm="agy", ppid=600, cwd=str(proj), fds={"5": str(lock_b)})
            real_listdir = os.listdir
            fd_601 = proc_root / "601" / "fd"

            def _deny_601(p):
                if Path(p) == fd_601:
                    raise PermissionError(errno.EACCES, "denied", str(p))
                return real_listdir(p)

            with patch("os.listdir", side_effect=_deny_601):
                r_unv = self._run_tmux_probe(
                    {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                    home=home,
                    proc_root=proc_root,
                    rt_dir=rt,
                    pane=pane,
                )
                self.assertTrue(r_unv["ok"])
                self.assertEqual((r_unv["cli"], r_unv["matched_by"]), ("workspace", "remote_cwd_only"))

            # 3. raw_tok == "", lock_released, pane has competing B + C -> workspace fallback (no mtime guess)
            _write_fake_proc(proc_root, 602, comm="agy", ppid=600, cwd=str(proj), fds={"5": str(lock_c)})
            r_bc = self._run_tmux_probe(
                {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
                pane=pane,
            )
            self.assertTrue(r_bc["ok"])
            self.assertEqual((r_bc["cli"], r_bc["matched_by"]), ("workspace", "remote_cwd_only"))

            # 4. Different outer token raw_tok == A8 while pane_title has B8, AND pane %1 has P's stale A record
            #    while Q in neighbor pane %2 holds A -> MUST terminate with not_found (no whole-machine escape!)
            _write_fake_proc(proc_root, 700, comm="zsh", ppid=1, cwd=str(proj))
            _write_fake_proc(proc_root, 701, comm="agy", ppid=700, cwd=str(proj), fds={"5": str(lock_a)})
            pane_b_title = {"pane_id": "%1", "pane_pid": 600, "cwd": str(proj), "pane_title": f"agy [#{cid_b[:8]}]"}
            r_diff_blocked = self._run_tmux_probe(
                {"v": 2, "title": f"agy [#{cid_a[:8]}] [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
                pane=pane_b_title,
            )
            self.assertFalse(r_diff_blocked["ok"])
            self.assertEqual(r_diff_blocked["reason"], "not_found")

    def test_tmux_invalid_and_other_process_or_cross_cli_b_never_recovered_only_same_pid_b(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt1 = _mk_trusted_runtime_dir(root, "rt1")
            rt2 = _mk_trusted_runtime_dir(root, "rt2")
            proj = root / "proj"
            proj.mkdir()

            cid_a = "aaaa4141-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbb4242-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            cid_sub = "cccc4343-cccc-4ccc-8ccc-cccccccccccc"
            tf_a, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "A")])
            tf_b, lock_b = _write_agy_session(home, cid_b, str(proj), [("user", "B")])
            tf_sub, lock_sub = _write_agy_session(home, cid_sub, str(proj), [("user", "sub")], subagent=True)

            # Shell 710 -> P=711 (registered for A/sub), Q=712 (holds B exclusively)
            _write_fake_proc(proc_root, 710, comm="zsh", ppid=1, cwd=str(proj))
            _write_fake_proc(proc_root, 711, comm="agy", ppid=710, cwd=str(proj), fds={})
            _write_fake_proc(proc_root, 712, comm="agy", ppid=710, cwd=str(proj), fds={"5": str(lock_b)})

            # 1. A is structurally rejected (subagent) while Q holds unique B -> MUST degrade to workspace
            _write_trusted_reg(
                rt1,
                "agy",
                cid_sub,
                {
                    "cli": "agy",
                    "session_id": cid_sub,
                    "tmux_pane": "%1",
                    "agent_pid": 711,
                    "jsonl_path": str(tf_sub),
                    "cwd": str(proj),
                },
            )
            pane_sub = {"pane_id": "%1", "pane_pid": 710, "cwd": str(proj), "pane_title": f"agy [#{cid_sub[:8]}]"}
            r_sub = self._run_tmux_probe(
                {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt1,
                pane=pane_sub,
            )
            self.assertTrue(r_sub["ok"])
            self.assertEqual((r_sub["cli"], r_sub["matched_by"]), ("workspace", "remote_cwd_only"))

            # 2. P released A and holds NO new lock, while Q=712 exclusively holds B -> MUST degrade to workspace
            _write_trusted_reg(
                rt1,
                "agy",
                cid_a,
                {
                    "cli": "agy",
                    "session_id": cid_a,
                    "tmux_pane": "%1",
                    "agent_pid": 711,
                    "jsonl_path": str(tf_a),
                    "cwd": str(proj),
                },
            )
            pane_a = {"pane_id": "%1", "pane_pid": 710, "cwd": str(proj), "pane_title": f"agy [#{cid_a[:8]}]"}
            r_q_only = self._run_tmux_probe(
                {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt1,
                pane=pane_a,
            )
            self.assertTrue(r_q_only["ok"])
            self.assertEqual((r_q_only["cli"], r_q_only["matched_by"]), ("workspace", "remote_cwd_only"))

            # 3. P released A and holds NO lock, while Q=713 runs codex (cross-CLI) -> MUST degrade to workspace
            (proc_root / "712" / "fd" / "5").unlink()
            cx_sid = "dddd4444-dddd-4ddd-8ddd-dddddddddddd"
            cx_jf = _write_codex_session(home, cx_sid, str(proj), [("user", "codex sibling")])
            _write_fake_proc(proc_root, 713, comm="codex", ppid=710, cwd=str(proj), fds={"6": str(cx_jf)})
            r_xcli = self._run_tmux_probe(
                {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt1,
                pane=pane_a,
            )
            self.assertTrue(r_xcli["ok"])
            self.assertEqual((r_xcli["cli"], r_xcli["matched_by"]), ("workspace", "remote_cwd_only"))

            # 4. Now P=711 itself holds B (and codex 713 removed) -> legitimate same-PID recovery of B!
            (proc_root / "713" / "fd" / "6").unlink()
            os.symlink(str(lock_b), proc_root / "711" / "fd" / "5")
            r_p_rec = self._run_tmux_probe(
                {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt1,
                pane=pane_a,
            )
            self.assertTrue(r_p_rec["ok"])
            self.assertEqual((r_p_rec["cli"], r_p_rec["session_id"], r_p_rec["matched_by"]), ("agy", cid_b, "remote_tmux_proc"))

            # 4b. Lock released with abnormal registered jsonl_path (cross-SID B or escaping path)
            #     MUST be classified as hard_reject (never lock_released recovery), even when P holds unique B
            cid_miss_a = "eeee4545-eeee-4eee-8eee-eeeeeeeeeeee"
            for bad_cid, bad_path in (
                (cid_miss_a, str(tf_b)),
                (cid_miss_a, str(root / "escape.jsonl")),
                (cid_a, str(tf_b)),
            ):
                bad_rec = {
                    "cli": "agy",
                    "session_id": bad_cid,
                    "tmux_pane": "%1",
                    "agent_pid": 711,
                    "jsonl_path": bad_path,
                    "cwd": str(proj),
                }
                self.assertEqual(
                    _remote_probe._validate_remote_registry_entry(
                        "agy",
                        bad_cid,
                        bad_rec,
                        home,
                        proc_root,
                        {},
                        matched_by="remote_tmux_title",
                        pane_pids={710, 711, 712},
                    ),
                    (None, "hard_reject", 0),
                )
                _write_trusted_reg(rt1, "agy", bad_cid, bad_rec)
                pane_bad = {"pane_id": "%1", "pane_pid": 710, "cwd": str(proj), "pane_title": f"agy [#{bad_cid[:8]}]"}
                r_bad = self._run_tmux_probe(
                    {"v": 2, "title": "tmux [@box]", "cwd_hint": str(proj)},
                    home=home,
                    proc_root=proc_root,
                    rt_dir=rt1,
                    pane=pane_bad,
                )
                self.assertTrue(r_bad["ok"])
                self.assertEqual((r_bad["cli"], r_bad["matched_by"]), ("workspace", "remote_cwd_only"))
            # Restore valid cid_a registry entry for step 5 multi-dir check
            _write_trusted_reg(
                rt1,
                "agy",
                cid_a,
                {
                    "cli": "agy",
                    "session_id": cid_a,
                    "tmux_pane": "%1",
                    "agent_pid": 711,
                    "jsonl_path": str(tf_a),
                    "cwd": str(proj),
                },
            )

            # 5. Multi-dir tmux priority (P2-1): rt1 has released P=711, rt2 has valid registered Q=712 holding A -> Q wins in both orders
            os.symlink(str(lock_a), proc_root / "712" / "fd" / "5")
            q_sub = proj / "q_pane_sub"
            q_sub.mkdir()
            _write_trusted_reg(
                rt2,
                "agy",
                cid_a,
                {
                    "cli": "agy",
                    "session_id": cid_a,
                    "tmux_pane": "%1",
                    "agent_pid": 712,
                    "jsonl_path": str(tf_a),
                    "cwd": str(q_sub),
                },
            )
            for dirs in ([rt1, rt2], [rt2, rt1]):
                r_multi = self._run_tmux_probe(
                    {"v": 2, "title": f"agy [#{cid_a[:8]}] [@box]"},
                    home=home,
                    proc_root=proc_root,
                    rt_dir=rt1,
                    pane=pane_a,
                    rt_dirs=dirs,
                )
                self.assertTrue(r_multi["ok"])
                self.assertEqual((r_multi["cli"], r_multi["session_id"], r_multi["cwd"]), ("agy", cid_a, str(q_sub)))
            self.assertTrue(lock_sub.is_file())

    def test_tmux_valid_zero_turn_neighbor_pane_isolation_and_different_outer_token_tier1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt = _mk_trusted_runtime_dir(root)
            proj = root / "proj"
            proj.mkdir()
            cid_a = "aaaa1212-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_other = "dddd3434-dddd-4ddd-8ddd-dddddddddddd"
            _, lock_a = _write_agy_session(home, cid_a, str(proj), create_transcript=False, mtime=400.0)
            _, lock_other = _write_agy_session(home, cid_other, str(proj), [("user", "OTHER_PANE")], mtime=500.0)

            _write_fake_proc(proc_root, 800, comm="zsh", ppid=1, cwd=str(proj))
            _write_fake_proc(proc_root, 801, comm="agy", ppid=800, cwd=str(proj), fds={"5": str(lock_a)})
            _write_fake_proc(proc_root, 850, comm="agy", ppid=1, cwd=str(proj), fds={"5": str(lock_other)})

            # Neighbor pane %2 stale/malformed record for cid_a MUST NOT pollute pane %1
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "tmux_pane": "%2", "agent_pid": True, "jsonl_path": ""},
            )
            pane = {"pane_id": "%1", "pane_pid": 800, "cwd": str(proj), "pane_title": f"agy [#{cid_a[:8]}]"}
            r_iso = self._run_tmux_probe(
                {"v": 2, "title": f"agy [#{cid_a[:8]}] [@box]"},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
                pane=pane,
            )
            self.assertTrue(r_iso["ok"])
            self.assertEqual((r_iso["cli"], r_iso["session_id"], r_iso["matched_by"]), ("agy", cid_a, "remote_tmux_title"))
            self.assertEqual(r_iso["turns"], [])

            # Pane %1 valid 0-turn registry hit: distinct reg_cwd proves registry hit won BEFORE /proc pane_cands
            reg_cwd = proj / "reg_sub"
            reg_cwd.mkdir()
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "tmux_pane": "%1", "agent_pid": 801, "jsonl_path": "", "cwd": str(reg_cwd)},
            )
            r_z = self._run_tmux_probe(
                {"v": 2, "title": f"agy [#{cid_a[:8]}] [@box]"},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
                pane=pane,
            )
            self.assertTrue(r_z["ok"])
            self.assertEqual((r_z["cli"], r_z["session_id"], r_z["matched_by"]), ("agy", cid_a, "remote_tmux_title"))
            self.assertEqual(r_z["turns"], [])
            self.assertEqual(r_z["cwd"], str(reg_cwd))

            # Different outer token (cid_other) NOT registered in pane %1 still falls through to Tier 1
            r_t1 = self._run_tmux_probe(
                {"v": 2, "title": f"agy [#{cid_other[:8]}] [@box]", "cwd_hint": str(proj)},
                home=home,
                proc_root=proc_root,
                rt_dir=rt,
                pane=pane,
            )
            self.assertTrue(r_t1["ok"])
            self.assertEqual((r_t1["cli"], r_t1["session_id"]), ("agy", cid_other))


class TestRemoteAgySubprocessAndConsumerContract(unittest.TestCase):
    def test_compressed_stdin_subprocess_parity_and_consumer_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rhome, rproc = root / "rhome", root / "rproc"
            rrt = _mk_trusted_runtime_dir(root, "rrt")
            proj = root / "proj"
            proj.mkdir()

            cid_a = "aaaa9090-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbb9090-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            cid_z = "cccc9090-cccc-4ccc-8ccc-cccccccccccc"
            tf_a, lock_a = _write_agy_session(rhome, cid_a, str(proj), [("user", "SUBPROC_A")])
            _, lock_b = _write_agy_session(rhome, cid_b, str(proj), [("user", "SUBPROC_B")])
            _, lock_z = _write_agy_session(rhome, cid_z, str(proj), create_transcript=False)

            _write_fake_proc(rproc, 901, comm="agy", cwd=str(proj), fds={"5": str(lock_a)})
            _write_fake_proc(rproc, 902, comm="agy", cwd=str(proj), fds={"5": str(lock_z)})
            _write_trusted_reg(
                rrt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 901, "jsonl_path": str(tf_a), "cwd": str(proj)},
            )
            _write_trusted_reg(
                rrt,
                "agy",
                cid_z,
                {"cli": "agy", "session_id": cid_z, "agent_pid": 902, "jsonl_path": "", "cwd": str(proj)},
            )
            probe_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(rhome),
                "XDG_RUNTIME_DIR": str(root / "xdg_rt"),
                "XDG_CACHE_HOME": str(root / "xdg_cache"),
                "AVI_REMOTE_PROC_ROOT": str(rproc),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rrt),
                "AVI_DISABLE_TMUX_PROBE": "1",
            }
            host_run_user = f"/run/user/{os.getuid()}/agent-voice-input"
            iso_wrapper = (
                "import errno, os, sys\n"
                f"_blk = {host_run_user!r}\n"
                "def _is_blk(p):\n"
                "    if isinstance(p, int):\n"
                "        return False\n"
                "    s = os.fsdecode(p)\n"
                "    return s == _blk or s.startswith(_blk + '/')\n"
                "class _IsoWrap:\n"
                "    def __init__(self, orig):\n"
                "        self._orig = orig\n"
                "    def __call__(self, *a, **kw):\n"
                "        p = a[0] if a else kw.get('path')\n"
                "        if p is not None and _is_blk(p):\n"
                "            raise FileNotFoundError(errno.ENOENT, 'isolated', os.fsdecode(p))\n"
                "        return self._orig(*a, **kw)\n"
                "for _fn in ('lstat', 'stat', 'scandir'):\n"
                "    setattr(os, _fn, _IsoWrap(getattr(os, _fn)))\n"
                "exec(compile(sys.stdin.read(), '<probe>', 'exec'), {'__name__': '__main__'})\n"
            )

            def _exec_both(req: dict[str, object]) -> dict[str, object]:
                p = subprocess.run(
                    [sys.executable, "-c", iso_wrapper],
                    input=build_probe_stdin_payload(req),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=probe_env,
                    timeout=5.0,
                    check=True,
                )
                sub_out = decode_probe_stdout(p.stdout)
                with patch.object(_remote_probe, "_candidate_runtime_dirs", return_value=[rrt]):
                    inproc_out = decode_probe_stdout(
                        _remote_probe.pack_probe_stdout(
                            _remote_probe.run_probe(req, env=probe_env, home_dir=rhome, proc_root=rproc)
                        )
                    )
                self.assertEqual(inproc_out, sub_out)
                return sub_out

            # 1. Valid registry hit parity
            resp_a = _exec_both({"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True})
            self.assertTrue(resp_a["ok"])
            self.assertEqual((resp_a["cli"], resp_a["session_id"]), ("agy", cid_a))

            # 2. Valid 0-turn live-lock hit parity
            resp_z = _exec_both({"v": 2, "token": cid_z[:8], "cli": "agy", "explicit_cli": True})
            self.assertTrue(resp_z["ok"])
            self.assertEqual((resp_z["cli"], resp_z["session_id"], resp_z["turns"], resp_z["etag"]), ("agy", cid_z, [], ""))

            # 3. P=901 switches A -> B while Q=903 holds A + flock -> subprocess parity returns not_found
            (rproc / "901" / "fd" / "5").unlink()
            os.symlink(str(lock_b), rproc / "901" / "fd" / "5")
            _write_fake_proc(rproc, 903, comm="agy", cwd=str(proj), fds={"5": str(lock_a)})
            with _hold_exclusive_flock(lock_a):
                resp_miss = _exec_both({"v": 2, "token": cid_a[:8], "cli": "agy", "explicit_cli": True})
                self.assertFalse(resp_miss["ok"])
                self.assertEqual(resp_miss["reason"], "not_found")

            # 4. Consumer contract: pre-warmed A, then 0-turn Z creates real remote agy state,
            #    and not_found returns None (does not resurrect A).
            host_cfg = RemoteHostConfig(name="box", ssh_target="user@box", aliases=("box",))
            rem_cfg = RemoteConfig(hosts=(host_cfg,))
            tracker = SessionTracker(
                runtime_dir=root / "lrt",
                proc_root=root / "no_proc",
                env={"HOME": str(root / "lhome"), "HOSTNAME": "localpc"},
                remote_cfg=rem_cfg,
            )
            try:
                st_a = tracker._apply_remote_probe_response(host_cfg, resp_a)
                self.assertIsNotNone(st_a)
                assert st_a is not None
                self.assertEqual((st_a.cli, st_a.session_id), ("agy", cid_a))

                st_z = tracker._apply_remote_probe_response(host_cfg, resp_z)
                self.assertIsNotNone(st_z)
                assert st_z is not None
                self.assertEqual((st_z.cli, st_z.session_id, st_z.clean_turns), ("agy", cid_z, []))

                ws_dir = root / "ws_only"
                ws_dir.mkdir()
                resp_ws = _exec_both({"v": 2, "title": "bash", "cwd_hint": str(ws_dir)})
                self.assertTrue(resp_ws["ok"])
                self.assertEqual((resp_ws["cli"], resp_ws["matched_by"]), ("workspace", "remote_cwd_only"))
                st_ws = tracker._apply_remote_probe_response(host_cfg, resp_ws)
                self.assertIsNotNone(st_ws)
                assert st_ws is not None
                self.assertEqual(
                    (st_ws.cli, st_ws.session_key),
                    ("workspace", f"remote:box:workspace:{resp_ws['session_id']}"),
                )

                st_miss = tracker._apply_remote_probe_response(host_cfg, resp_miss)
                self.assertIsNone(st_miss)
            finally:
                tracker.close()

    def test_short_6_and_7_char_tags_fail_closed_across_remote_registry_proc_storage_and_tmux_pane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, proc_root = root / "home", root / "proc"
            rt1 = _mk_trusted_runtime_dir(root, "rt1")
            rt2 = _mk_trusted_runtime_dir(root, "rt2")
            repo_a, repo_b = root / "repo_a", root / "repo_b"
            for d in (home, proc_root, repo_a, repo_b):
                d.mkdir(parents=True, exist_ok=True)

            sid_a = "0196abc1-1111-4111-8111-111111111111"
            sid_b = "0196abc2-2222-4222-8222-222222222222"
            jf_a = _write_codex_session(home, sid_a, str(repo_a), [("user", "remote A")])
            jf_b = _write_codex_session(home, sid_b, str(repo_b), [("user", "remote B")])
            os.utime(jf_a, (4000.0, 4000.0))
            os.utime(jf_b, (4100.0, 4100.0))

            _write_fake_proc(proc_root, 301, comm="codex", cwd=str(repo_a), fds={"6": str(jf_a)})
            _write_fake_proc(proc_root, 302, comm="codex", cwd=str(repo_b), fds={"6": str(jf_b)})

            # 1. Multiple valid SSH registry records sharing 6/7-char prefix: fail closed (never fall through to /proc)
            _write_trusted_reg(
                rt1, "codex", sid_a, {"cli": "codex", "session_id": sid_a, "agent_pid": 301, "jsonl_path": str(jf_a)}
            )
            _write_trusted_reg(
                rt1, "codex", sid_b, {"cli": "codex", "session_id": sid_b, "agent_pid": 302, "jsonl_path": str(jf_b)}
            )
            for short_tok in ("0196ab", "0196abc"):
                self.assertIsNone(
                    _remote_probe._lookup_by_token(short_tok, "codex", True, home, proc_root, (rt1,), {}),
                    f"multi-valid SSH registry must fail closed for {short_tok}",
                )
                self.assertIsNone(
                    _remote_probe._lookup_by_token(short_tok, None, False, home, proc_root, (rt1,), {}),
                    f"multi-valid SSH registry (implicit CLI) must fail closed for {short_tok}",
                )
            hit_8a = _remote_probe._lookup_by_token("0196abc1", "codex", True, home, proc_root, (rt1,), {})
            hit_8b = _remote_probe._lookup_by_token("0196abc2", "codex", True, home, proc_root, (rt1,), {})
            self.assertIsNotNone(hit_8a)
            self.assertIsNotNone(hit_8b)
            assert hit_8a is not None and hit_8b is not None
            self.assertEqual(hit_8a["session_id"], sid_a)
            self.assertEqual(hit_8b["session_id"], sid_b)

            # 2. Same SID registered across two runtime dirs (rt1 + rt2): NOT ambiguous for 6/7-char tags.
            for f in (rt1 / "sessions").glob("*.json"):
                f.unlink()
            _write_trusted_reg(
                rt1, "codex", sid_a, {"cli": "codex", "session_id": sid_a, "agent_pid": 301, "jsonl_path": str(jf_a)}
            )
            _write_trusted_reg(
                rt2, "codex", sid_a, {"cli": "codex", "session_id": sid_a, "agent_pid": 301, "jsonl_path": str(jf_a)}
            )
            for short_tok in ("0196ab", "0196abc"):
                hit_dup = _remote_probe._lookup_by_token(short_tok, "codex", True, home, proc_root, (rt1, rt2), {})
                self.assertIsNotNone(hit_dup, f"same SID across two runtime dirs must resolve for {short_tok}")
                assert hit_dup is not None
                self.assertEqual((hit_dup["session_id"], hit_dup["matched_by"]), (sid_a, "remote_registry"))

            # 3. Unregistered remote /proc dual-candidate conflict: 6/7-char fail closed regardless of mtime; 8-char works.
            for rt_d in (rt1, rt2):
                for f in (rt_d / "sessions").glob("*.json"):
                    f.unlink()
            for mtime_a, mtime_b in ((4000.0, 4100.0), (4200.0, 4100.0)):
                os.utime(jf_a, (mtime_a, mtime_a))
                os.utime(jf_b, (mtime_b, mtime_b))
                for short_tok in ("0196ab", "0196abc"):
                    self.assertIsNone(
                        _remote_probe._lookup_by_token(short_tok, "codex", True, home, proc_root, (rt1,), {}),
                        f"remote /proc dual candidates must fail closed for {short_tok}",
                    )
                hit_p8 = _remote_probe._lookup_by_token("0196abc1", "codex", True, home, proc_root, (rt1,), {})
                self.assertIsNotNone(hit_p8)
                assert hit_p8 is not None
                self.assertEqual(hit_p8["session_id"], sid_a)

            # 4. Unregistered remote storage dual-candidate conflict (empty /proc): 6/7-char fail closed; 8-char works.
            empty_proc = root / "empty_proc"
            empty_proc.mkdir()
            for short_tok in ("0196ab", "0196abc"):
                self.assertIsNone(
                    _remote_probe._lookup_by_token(short_tok, "codex", True, home, empty_proc, (rt1,), {}),
                    f"remote storage dual candidates must fail closed for {short_tok}",
                )
            hit_s8 = _remote_probe._lookup_by_token("0196abc2", "codex", True, home, empty_proc, (rt1,), {})
            self.assertIsNotNone(hit_s8)
            assert hit_s8 is not None
            self.assertEqual(hit_s8["session_id"], sid_b)

            # 5. Remote tmux pane-internal short-tag conflict: two colliding processes in same pane must NOT pick by mtime.
            pane_proc = root / "pane_proc"
            pane_proc.mkdir()
            _write_fake_proc(pane_proc, 400, comm="bash", ppid=1, cwd=str(repo_a), fds={})
            _write_fake_proc(pane_proc, 401, comm="codex", ppid=400, cwd=str(repo_a), fds={"6": str(jf_a)})
            _write_fake_proc(pane_proc, 402, comm="codex", ppid=400, cwd=str(repo_a), fds={"6": str(jf_b)})
            fake_pane = {
                "pane_id": "%7",
                "pane_pid": 400,
                "cwd": str(repo_a),
                "pane_title": "codex [#0196abc]",
            }
            env = {"HOME": str(home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt1)}
            with patch.object(_remote_probe, "_probe_remote_tmux_active_pane", return_value=fake_pane):
                # Pane-title short tag only (no outer token) -> degrades to workspace-only, never picks codex by mtime
                hit_pt, err_pt = _remote_probe._resolve_remote_session(
                    {"v": 2, "title": "tmux: repo_a", "cwd_hint": str(repo_a)},
                    home,
                    pane_proc,
                    env,
                )
                self.assertEqual(err_pt, "")
                self.assertIsNotNone(hit_pt)
                assert hit_pt is not None
                self.assertEqual(hit_pt["cli"], "workspace")

                # Outer request carries colliding 6-char token NOT in pane_title -> terminates not_found (no escape)
                hit_ot, err_ot = _remote_probe._resolve_remote_session(
                    {"v": 2, "token": "0196ab", "cli": "codex", "explicit_cli": True, "cwd_hint": str(repo_a)},
                    home,
                    pane_proc,
                    env,
                )
                self.assertIsNone(hit_ot)
                self.assertEqual(err_ot, "not_found")

                # Pane-bound registry dual-candidate conflict inside %7 -> must genuinely exercise
                # _lookup_pane_bound_registry_token (not short-circuited by dual /proc FDs)
                pane_reg_proc = root / "pane_reg_proc"
                pane_reg_proc.mkdir()
                _write_fake_proc(pane_reg_proc, 400, comm="bash", ppid=1, cwd=str(repo_a), fds={})
                _write_fake_proc(pane_reg_proc, 401, comm="codex", ppid=400, cwd=str(repo_a), fds={})
                _write_fake_proc(pane_reg_proc, 402, comm="codex", ppid=400, cwd=str(repo_a), fds={})
                _write_trusted_reg(
                    rt1,
                    "codex",
                    sid_a,
                    {"cli": "codex", "session_id": sid_a, "agent_pid": 401, "jsonl_path": str(jf_a), "tmux_pane": "%7"},
                )
                _write_trusted_reg(
                    rt1,
                    "codex",
                    sid_b,
                    {"cli": "codex", "session_id": sid_b, "agent_pid": 402, "jsonl_path": str(jf_b), "tmux_pane": "%7"},
                )
                reg_scan_amb_calls: list[list[bool]] = []
                orig_scan_reg = _remote_probe._scan_remote_registry_token

                def _spy_scan_reg(*args, **kwargs):
                    res = orig_scan_reg(*args, **kwargs)
                    amb = kwargs.get("ambiguous_out")
                    if amb is not None:
                        reg_scan_amb_calls.append(list(amb))
                    return res

                with patch.object(_remote_probe, "_scan_remote_registry_token", side_effect=_spy_scan_reg):
                    hit_pr, err_pr = _remote_probe._resolve_remote_session(
                        {"v": 2, "token": "0196ab", "cli": "codex", "explicit_cli": True, "cwd_hint": str(repo_a)},
                        home,
                        pane_reg_proc,
                        env,
                    )
                    self.assertIsNone(hit_pr)
                    self.assertEqual(err_pr, "not_found")
                    self.assertEqual(reg_scan_amb_calls, [[True]])

                    # Implicit CLI also exercises the may_involve_agy pane-bound registry ambiguity check
                    reg_scan_amb_calls.clear()
                    hit_pr_imp, err_pr_imp = _remote_probe._resolve_remote_session(
                        {"v": 2, "token": "0196ab", "cli": "", "explicit_cli": False, "cwd_hint": str(repo_a)},
                        home,
                        pane_reg_proc,
                        env,
                    )
                    self.assertIsNone(hit_pr_imp)
                    self.assertEqual(err_pr_imp, "not_found")
                    self.assertEqual(reg_scan_amb_calls, [[True]])

                    # Explicit 8-char token in same registry-only pane resolves exact session via pane registry
                    hit_pr8, err_pr8 = _remote_probe._resolve_remote_session(
                        {"v": 2, "token": "0196abc1", "cli": "codex", "explicit_cli": True, "cwd_hint": str(repo_a)},
                        home,
                        pane_reg_proc,
                        env,
                    )
                    self.assertEqual(err_pr8, "")
                    self.assertIsNotNone(hit_pr8)
                    assert hit_pr8 is not None
                    self.assertEqual((hit_pr8["cli"], hit_pr8["session_id"]), ("codex", sid_a))

                # Explicit 8-char outer token inside same pane still resolves exact session!
                hit_ok8, err_ok8 = _remote_probe._resolve_remote_session(
                    {"v": 2, "token": "0196abc1", "cli": "codex", "explicit_cli": True, "cwd_hint": str(repo_a)},
                    home,
                    pane_proc,
                    env,
                )
                self.assertEqual(err_ok8, "")
                self.assertIsNotNone(hit_ok8)
                assert hit_ok8 is not None
                self.assertEqual((hit_ok8["cli"], hit_ok8["session_id"]), ("codex", sid_a))

    def test_ssh_short_tag_storage_scan_does_not_truncate_at_16_and_rejects_cap_hit(self) -> None:
        """For 6/7-char short tags, storage scan must NOT falsely prove uniqueness when >16 files
        include filtered subagent transcripts, must reject if scan hits its cap without finishing,
        and must still resolve unique sessions or 8-char prefixes normally."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            empty_proc = root / "empty_proc"
            rt = root / "rt"
            repo = root / "repo"
            for d in (home, empty_proc, rt, repo):
                d.mkdir(parents=True)

            # Codex: 16 newer subagent rollouts (filtered out by source != "cli") + 2 older valid root rollouts
            sdir = home / ".codex" / "sessions" / "2026" / "04" / "15"
            sdir.mkdir(parents=True)
            sid_a = "0196abc1-1111-4111-8111-111111111111"
            sid_b = "0196abc2-2222-4222-8222-222222222222"
            jf_a = sdir / f"rollout-2026-04-15T10-00-00-{sid_a}.jsonl"
            jf_b = sdir / f"rollout-2026-04-15T09-00-00-{sid_b}.jsonl"
            jf_a.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid_a, "cwd": str(repo), "source": "cli"}}) + "\n",
                encoding="utf-8",
            )
            jf_b.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid_b, "cwd": str(repo), "source": "cli"}}) + "\n",
                encoding="utf-8",
            )
            os.utime(jf_a, (2000.0, 2000.0))
            os.utime(jf_b, (1900.0, 1900.0))
            for idx in range(16):
                sub_sid = f"0196ab{idx:02x}-9999-4999-8999-999999999999"
                sub_f = sdir / f"rollout-2026-04-15T11-{idx:02d}-00-{sub_sid}.jsonl"
                sub_f.write_text(
                    json.dumps(
                        {"type": "session_meta", "payload": {"id": sub_sid, "cwd": str(repo), "source": {"subagent": "review"}}}
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.utime(sub_f, (3000.0 + idx, 3000.0 + idx))

            # 1. With 16 subagents newer than sid_a and sid_b, old [:16] would have missed sid_b (or both);
            #    new scan sees both valid root sessions and rejects 6/7-char short tag!
            self.assertIsNone(_remote_probe._lookup_by_token("0196ab", "codex", True, home, empty_proc, (rt,), {}))
            self.assertIsNone(_remote_probe._lookup_by_token("0196abc", "codex", True, home, empty_proc, (rt,), {}))

            # 2. Remove sid_b -> 16 filtered subagents + 1 valid root session (17 files total):
            #    scan finishes completely and proves uniqueness -> resolves sid_a!
            jf_b.unlink()
            hit_unique = _remote_probe._lookup_by_token("0196ab", "codex", True, home, empty_proc, (rt,), {})
            self.assertIsNotNone(hit_unique)
            assert hit_unique is not None
            self.assertEqual(hit_unique["session_id"], sid_a)

            # 3. Scan hits _SHORT_TAG_STORAGE_SCAN_LIMIT before scanning all files -> cannot prove uniqueness -> None!
            #    Place valid root session jf_a inside the top-4 newest files (1 valid + 3 filtered subagents,
            #    plus remaining uninspected files after index 3) so returning None strictly depends on
            #    short_scan_truncated protection; 8-char prefix remains unaffected!
            os.utime(jf_a, (4000.0, 4000.0))
            with patch.object(_remote_probe, "_SHORT_TAG_STORAGE_SCAN_LIMIT", 4):
                self.assertIsNone(_remote_probe._lookup_by_token("0196ab", "codex", True, home, empty_proc, (rt,), {}))
                hit_8 = _remote_probe._lookup_by_token("0196abc1", "codex", True, home, empty_proc, (rt,), {})
                self.assertIsNotNone(hit_8)
                assert hit_8 is not None
                self.assertEqual(hit_8["session_id"], sid_a)

            # 4. Claude sidechain files (>16) + 2 valid root sessions -> rejects 6/7-char; 1 valid -> resolves; cap hit -> None
            cl_dir = home / ".claude" / "projects" / "proj-a"
            cl_dir.mkdir(parents=True)
            csid_a = "0197def1-1111-4111-8111-111111111111"
            csid_b = "0197def2-2222-4222-8222-222222222222"
            cf_a = cl_dir / f"{csid_a}.jsonl"
            cf_b = cl_dir / f"{csid_b}.jsonl"
            cf_a.write_text(
                json.dumps({"type": "user", "isSidechain": False, "sessionId": csid_a, "cwd": str(repo), "message": {"role": "user", "content": "hi"}})
                + "\n",
                encoding="utf-8",
            )
            cf_b.write_text(
                json.dumps({"type": "user", "isSidechain": False, "sessionId": csid_b, "cwd": str(repo), "message": {"role": "user", "content": "hi"}})
                + "\n",
                encoding="utf-8",
            )
            os.utime(cf_a, (2000.0, 2000.0))
            os.utime(cf_b, (1900.0, 1900.0))
            for idx in range(16):
                sc_sid = f"0197de{idx:02x}-9999-4999-8999-999999999999"
                sc_f = cl_dir / f"{sc_sid}.jsonl"
                sc_f.write_text(
                    json.dumps({"type": "user", "isSidechain": True, "sessionId": sc_sid, "cwd": str(repo)}) + "\n",
                    encoding="utf-8",
                )
                os.utime(sc_f, (3000.0 + idx, 3000.0 + idx))

            self.assertIsNone(_remote_probe._lookup_by_token("0197de", "claude", True, home, empty_proc, (rt,), {}))
            cf_b.unlink()
            hit_cl_unique = _remote_probe._lookup_by_token("0197de", "claude", True, home, empty_proc, (rt,), {})
            self.assertIsNotNone(hit_cl_unique)
            assert hit_cl_unique is not None
            self.assertEqual(hit_cl_unique["session_id"], csid_a)
            os.utime(cf_a, (4000.0, 4000.0))
            with patch.object(_remote_probe, "_SHORT_TAG_STORAGE_SCAN_LIMIT", 4):
                self.assertIsNone(_remote_probe._lookup_by_token("0197de", "claude", True, home, empty_proc, (rt,), {}))
                hit_cl_8 = _remote_probe._lookup_by_token("0197def1", "claude", True, home, empty_proc, (rt,), {})
                self.assertIsNotNone(hit_cl_8)
                assert hit_cl_8 is not None
                self.assertEqual(hit_cl_8["session_id"], csid_a)


class TestFlockFailClosedSemantics(unittest.TestCase):
    """Strict fail-closed semantics for ``_is_flock_held`` and all non-/proc callers."""

    def test_is_flock_held_missing_fcntl_and_local_short_tag_fail_closed_cross_platform(self) -> None:
        """Cross-platform (no fcntl / no os.getuid): missing fcntl and local 6/7-char short tags fail closed."""
        from agent_voice_input import session_ctx, session_registry
        from agent_voice_input._tmux import TmuxServerSnapshot
        from agent_voice_input.session_model import TitleHint

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proj = root / "proj"
            proj.mkdir()
            missing_proc = root / "no_proc"

            cid_a = "a1b2c3d1-1111-4111-8111-111111111111"
            cid_b = "a1b2c3d2-2222-4222-8222-222222222222"
            _, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "sess A")])
            _, lock_b = _write_agy_session(home, cid_b, str(proj), [("user", "sess B")])
            missing_lock = home / ".gemini" / "antigravity-cli" / "presence" / "deadbeef.lock"

            # 1. Legitimate ENOENT returns False without needing fcntl
            self.assertFalse(_remote_probe._is_flock_held(missing_lock))

            # 2. Missing fcntl (e.g. Windows host) MUST raise NotImplementedError -> local owner_unverified
            with patch.dict(sys.modules, {"fcntl": None}):
                with self.assertRaises(NotImplementedError):
                    _remote_probe._is_flock_held(lock_a)
                with patch.object(session_discovery, "_effective_is_wsl", return_value=False):
                    self.assertEqual(
                        session_discovery._inspect_agy_root_meta(cid_a, home, missing_proc, owner_pid=0)[0],
                        "owner_unverified",
                    )

            def _selective_flock_err(p: Path) -> bool:
                if Path(p).name == lock_a.name:
                    return True
                raise OSError(errno.ENOLCK, "lock probe failed", str(p))

            real_lstat = os.lstat

            def _lstat_eio_b(p, *a, **kw):
                if Path(os.fspath(p)).name == lock_b.name:
                    raise OSError(errno.EIO, "i/o error", os.fspath(p))
                return real_lstat(p, *a, **kw)

            # 3. Local _inspect_agy_root_meta MUST return owner_unverified (not lock_released) on lstat EIO
            with (
                patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                patch("os.lstat", side_effect=_lstat_eio_b),
            ):
                self.assertEqual(
                    session_discovery._inspect_agy_root_meta(cid_b, home, missing_proc, owner_pid=0)[0],
                    "owner_unverified",
                )

            # 4. Local _lookup_by_short_prefix & SessionTracker._resolve_explicit_title_hint:
            #    both flock ENOLCK and lstat EIO on B MUST reject 6/7-char tags, while 8-char hits A.
            tracker = SessionTracker(home_dir=home, proc_root=missing_proc)

            def _resolve_via_tracker(tok: str):
                hint = TitleHint(cli="agy", session_token=tok, is_full_uuid=False, explicit_cli=True)
                rctx = session_ctx._ResolveCtx(
                    window_title=f"[agy:#{tok}]",
                    window_pid=0,
                    window_process="Terminal",
                    bundle_id="",
                    document="",
                    rt_dirs=[],
                    norm_tty="",
                    norm_cwd="",
                    hint=hint,
                    tmux_snap=TmuxServerSnapshot(),
                    has_proc=False,
                    is_real_proc=False,
                    is_real_darwin=False,
                    claimed_claude={},
                    all_tmux_pids=set(),
                    eff_title=f"[agy:#{tok}]",
                    allow_unscoped_fallback=False,
                )
                return tracker._resolve_explicit_title_hint(rctx, early_tty_is_tmux_client=False)

            with (
                patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                patch.object(session_discovery, "is_agy_presence_lock_held_nonproc", side_effect=_selective_flock_err),
            ):
                for short_tok in ("a1b2c3", "a1b2c3d"):
                    hint = TitleHint(cli="agy", session_token=short_tok, is_full_uuid=False, explicit_cli=True)
                    hit, verdict = session_registry._lookup_by_short_prefix(hint, home, missing_proc, [])
                    self.assertIsNone(hit)
                    self.assertTrue(verdict.ambiguous)
                    self.assertTrue(verdict.agy_owner_unverified)
                    handled, resolved = _resolve_via_tracker(short_tok)
                    self.assertTrue(handled)
                    self.assertIsNone(resolved)
                hit8, verdict8 = session_registry._lookup_by_short_prefix(
                    TitleHint(cli="agy", session_token="a1b2c3d1", is_full_uuid=False, explicit_cli=True),
                    home,
                    missing_proc,
                    [],
                )
                self.assertIsNotNone(hit8)
                assert hit8 is not None
                self.assertEqual(hit8.session_id, cid_a)
                self.assertFalse(verdict8.ambiguous)
                handled8, resolved8 = _resolve_via_tracker("a1b2c3d1")
                self.assertTrue(handled8)
                self.assertIsNotNone(resolved8)
                assert resolved8 is not None
                self.assertEqual(resolved8.session_id, cid_a)

            with (
                patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                patch.object(session_discovery, "is_agy_presence_lock_held_nonproc", return_value=True),
                patch("os.lstat", side_effect=_lstat_eio_b),
            ):
                for short_tok in ("a1b2c3", "a1b2c3d"):
                    hint = TitleHint(cli="agy", session_token=short_tok, is_full_uuid=False, explicit_cli=True)
                    hit, verdict = session_registry._lookup_by_short_prefix(hint, home, missing_proc, [])
                    self.assertIsNone(hit)
                    self.assertTrue(verdict.ambiguous)
                    self.assertTrue(verdict.agy_owner_unverified)
                    handled, resolved = _resolve_via_tracker(short_tok)
                    self.assertTrue(handled)
                    self.assertIsNone(resolved)
                handled8, resolved8 = _resolve_via_tracker("a1b2c3d1")
                self.assertTrue(handled8)
                self.assertIsNotNone(resolved8)
                assert resolved8 is not None
                self.assertEqual(resolved8.session_id, cid_a)

    @unittest.skipIf(os.name == "nt", "POSIX remote probe requires os.getuid / fcntl")
    def test_remote_short_tag_fail_closed_fault_injection_posix(self) -> None:
        """Remote probe 6/7-char short tags fail closed on ENOLCK, lock lstat EIO, or presence dir lstat EIO."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proj = root / "proj"
            proj.mkdir()
            missing_proc = root / "no_proc"

            cid_a = "a1b2c3d1-1111-4111-8111-111111111111"
            cid_b = "a1b2c3d2-2222-4222-8222-222222222222"
            _, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "sess A")])
            _, lock_b = _write_agy_session(home, cid_b, str(proj), [("user", "sess B")])

            # Missing fcntl -> remote _inspect_remote_agy_lock returns owner_unverified
            with patch.dict(sys.modules, {"fcntl": None}):
                self.assertEqual(
                    _remote_probe._inspect_remote_agy_lock(home, missing_proc, cid_a, 0),
                    "owner_unverified",
                )

            def _selective_flock_err(p: Path) -> bool:
                if Path(p).name == lock_a.name:
                    return True
                raise OSError(errno.ENOLCK, "lock probe failed", str(p))

            # B flock ENOLCK -> 6/7-char None, 8-char resolves A
            with patch.object(_remote_probe, "_is_flock_held", side_effect=_selective_flock_err):
                for short_tok in ("a1b2c3", "a1b2c3d"):
                    self.assertIsNone(
                        _remote_probe._lookup_by_token(short_tok, "agy", True, home, missing_proc, (), {})
                    )
                hit_rem_a = _remote_probe._lookup_by_token("a1b2c3d1", "agy", True, home, missing_proc, (), {})
                self.assertIsNotNone(hit_rem_a)
                assert hit_rem_a is not None
                self.assertEqual(hit_rem_a["session_id"], cid_a)

            real_lstat = os.lstat

            def _lstat_eio_b(p, *a, **kw):
                if Path(os.fspath(p)).name == lock_b.name:
                    raise OSError(errno.EIO, "i/o error", os.fspath(p))
                return real_lstat(p, *a, **kw)

            # B lstat EIO -> 6/7-char None, 8-char resolves A
            with (
                patch.object(_remote_probe, "_is_flock_held", return_value=True),
                patch("os.lstat", side_effect=_lstat_eio_b),
            ):
                for short_tok in ("a1b2c3", "a1b2c3d"):
                    self.assertIsNone(
                        _remote_probe._lookup_by_token(short_tok, "agy", True, home, missing_proc, (), {})
                    )
                hit_rem_a2 = _remote_probe._lookup_by_token("a1b2c3d1", "agy", True, home, missing_proc, (), {})
                self.assertIsNotNone(hit_rem_a2)
                assert hit_rem_a2 is not None
                self.assertEqual(hit_rem_a2["session_id"], cid_a)

    @unittest.skipIf(os.name == "nt", "POSIX host-specific fcntl.flock & uid checks")
    def test_is_flock_held_posix_real_flock_and_error_classification(self) -> None:
        import fcntl

        from agent_voice_input import session_registry, session_title
        from agent_voice_input.session_model import TitleHint

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proj = root / "proj"
            proj.mkdir()
            missing_proc = root / "no_proc"
            rt = _mk_trusted_runtime_dir(root)

            cid_a = "a1b2c3d1-1111-4111-8111-111111111111"
            tf_a, lock_a = _write_agy_session(home, cid_a, str(proj), [("user", "sess A")])

            # 1. Raced unlink between stat and os.open -> False
            real_open = os.open

            def _open_enoent(p, *a, **kw):
                if os.fspath(p) == str(lock_a):
                    raise FileNotFoundError(errno.ENOENT, "vanished", os.fspath(p))
                return real_open(p, *a, **kw)

            with patch("os.open", side_effect=_open_enoent):
                self.assertFalse(_remote_probe._is_flock_held(lock_a))

            # 2. Normal unlocked vs held contention
            self.assertFalse(_remote_probe._is_flock_held(lock_a))
            with _hold_exclusive_flock(lock_a):
                self.assertTrue(_remote_probe._is_flock_held(lock_a))

            # 3. Non-ENOENT os.open errors (EMFILE, EACCES, EIO) MUST propagate OSError -> owner_unverified
            for err_no in (errno.EMFILE, errno.EACCES, errno.EIO):
                def _open_err(p, *a, _e=err_no, **kw):
                    if os.fspath(p) == str(lock_a):
                        raise OSError(_e, "open failure", os.fspath(p))
                    return real_open(p, *a, **kw)

                with self.subTest(open_errno=err_no), patch("os.open", side_effect=_open_err):
                    with self.assertRaises(OSError):
                        _remote_probe._is_flock_held(lock_a)
                    self.assertEqual(
                        _remote_probe._inspect_remote_agy_lock(home, missing_proc, cid_a, 0),
                        "owner_unverified",
                    )
                    with patch.object(session_discovery, "_effective_is_wsl", return_value=False):
                        self.assertEqual(
                            session_discovery._inspect_agy_root_meta(cid_a, home, missing_proc, owner_pid=0)[0],
                            "owner_unverified",
                        )

            # 4. Non-contention fcntl.flock errors (ENOLCK, EIO, EACCES) MUST propagate OSError -> owner_unverified
            for err_no in (errno.ENOLCK, errno.EIO, errno.EACCES):
                with self.subTest(flock_errno=err_no), patch.object(
                    fcntl, "flock", side_effect=OSError(err_no, "flock failure")
                ):
                    with self.assertRaises(OSError):
                        _remote_probe._is_flock_held(lock_a)
                    self.assertEqual(
                        _remote_probe._inspect_remote_agy_lock(home, missing_proc, cid_a, 0),
                        "owner_unverified",
                    )
                    with patch.object(session_discovery, "_effective_is_wsl", return_value=False):
                        self.assertEqual(
                            session_discovery._inspect_agy_root_meta(cid_a, home, missing_proc, owner_pid=0)[0],
                            "owner_unverified",
                        )

            # Explicit EAGAIN / EWOULDBLOCK still means held (True)
            for cont_err in (errno.EAGAIN, errno.EWOULDBLOCK):
                with patch.object(fcntl, "flock", side_effect=OSError(cont_err, "busy")):
                    self.assertTrue(_remote_probe._is_flock_held(lock_a))

            # 5. Local session_registry propagates agy_owner_unverified=True on non-/proc flock error (even pid=0)
            _write_trusted_reg(
                rt,
                "agy",
                cid_a,
                {"cli": "agy", "session_id": cid_a, "agent_pid": 0, "jsonl_path": str(tf_a), "cwd": str(proj)},
            )
            with (
                patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                patch.object(
                    session_discovery,
                    "is_agy_presence_lock_held_nonproc",
                    side_effect=OSError(errno.EIO, "io error"),
                ),
            ):
                hit_reg, verdict = session_registry._lookup_in_registry_detailed(
                    TitleHint(cli="agy", session_token=cid_a[:8], is_full_uuid=False, explicit_cli=True),
                    (rt,),
                    home,
                    missing_proc,
                )
                self.assertIsNone(hit_reg)
                self.assertTrue(verdict.agy_owner_unverified)
                self.assertTrue(verdict.agy_reg_rejected)

                # 6. session_title.update_agy_session fails closed (False) on flock OSError
                ok_title = session_title.update_agy_session(
                    {"conversationId": cid_a},
                    env={"HOME": str(home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)},
                    home=home,
                    proc_root=missing_proc,
                    runtime_dir=rt,
                )
                self.assertFalse(ok_title)

    def test_local_real_short_title_cross_cli_dir_stat_and_scandir_fail_closed_cross_platform(self) -> None:
        """Real 6/7-char titles with cross-CLI collision fail closed on presence dir stat/scandir EIO/EACCES."""
        from agent_voice_input import session_ctx
        from agent_voice_input._tmux import TmuxServerSnapshot
        from agent_voice_input.session_model import parse_window_title_hint

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proj = root / "proj"
            proj.mkdir()
            missing_proc = root / "no_proc"
            pdir = home / ".gemini" / "antigravity-cli" / "presence"

            cid_a = "a1b2c3d1-1111-4111-8111-111111111111"
            sid_codex = "a1b2c3d9-9999-4999-8999-999999999999"
            _write_agy_session(home, cid_a, str(proj), [("user", "agy A")])
            _write_codex_session(home, sid_codex, str(proj), [("user", "codex D9")])
            (pdir / ".hidden.lock").write_text("", encoding="utf-8")

            tracker = SessionTracker(home_dir=home, proc_root=missing_proc)

            def _resolve_title(title: str):
                hint = parse_window_title_hint(title)
                self.assertIsNotNone(hint)
                assert hint is not None
                rctx = session_ctx._ResolveCtx(
                    window_title=title,
                    window_pid=0,
                    window_process="Terminal",
                    bundle_id="",
                    document="",
                    rt_dirs=[],
                    norm_tty="",
                    norm_cwd="",
                    hint=hint,
                    tmux_snap=TmuxServerSnapshot(),
                    has_proc=False,
                    is_real_proc=False,
                    is_real_darwin=False,
                    claimed_claude={},
                    all_tmux_pids=set(),
                    eff_title=title,
                    allow_unscoped_fallback=False,
                )
                return tracker._resolve_explicit_title_hint(rctx, early_tty_is_tmux_client=False)

            # Verify real 6/7-char titles parse with explicit_cli=False (cross-CLI search enabled)
            for short_title in ("agy [§a1b2c3]", "agy [#a1b2c3d]"):
                parsed = parse_window_title_hint(short_title)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertFalse(parsed.explicit_cli)

            # 1. Both agy & Codex alive -> 6/7-char rejected as ambiguous; 8-char resolves exact match
            with (
                patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                patch.object(session_discovery, "is_agy_presence_lock_held_nonproc", return_value=True),
            ):
                for short_title in ("agy [§a1b2c3]", "agy [#a1b2c3d]"):
                    self.assertEqual(_resolve_title(short_title), (True, None))
                handled_c, hit_c = _resolve_title("codex [#a1b2c3d9]")
                self.assertTrue(handled_c)
                self.assertIsNotNone(hit_c)
                assert hit_c is not None
                self.assertEqual((hit_c.cli, hit_c.session_id), ("codex", sid_codex))

            # 2. presence dir os.stat() EIO -> _inspect_agy_root_meta returns owner_unverified;
            #    6/7-char real titles MUST fail closed and NEVER pick Codex.
            real_stat = os.stat

            def _stat_eio_pdir(p, *a, **kw):
                if os.fspath(p) == str(pdir):
                    raise OSError(errno.EIO, "dir stat i/o error", os.fspath(p))
                return real_stat(p, *a, **kw)

            with (
                patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                patch.object(session_discovery, "is_agy_presence_lock_held_nonproc", return_value=True),
                patch("os.stat", side_effect=_stat_eio_pdir),
            ):
                self.assertEqual(
                    session_discovery._inspect_agy_root_meta(cid_a, home, missing_proc, owner_pid=0)[0],
                    "owner_unverified",
                )
                for short_title in ("agy [§a1b2c3]", "agy [#a1b2c3d]"):
                    self.assertEqual(_resolve_title(short_title), (True, None))
                handled_c, hit_c = _resolve_title("codex [#a1b2c3d9]")
                self.assertTrue(handled_c)
                self.assertIsNotNone(hit_c)
                assert hit_c is not None
                self.assertEqual((hit_c.cli, hit_c.session_id), ("codex", sid_codex))

            # 3. presence dir os.scandir() EIO / EACCES -> 6/7-char fail closed (never hit Codex), 8-char still works
            real_scandir = os.scandir
            for err_no in (errno.EIO, errno.EACCES):
                def _scandir_err(p=".", *a, _e=err_no, **kw):
                    if os.fspath(p) == str(pdir):
                        raise OSError(_e, "scandir failure", os.fspath(p))
                    return real_scandir(p, *a, **kw)

                with (
                    self.subTest(local_scandir_errno=err_no),
                    patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                    patch.object(session_discovery, "is_agy_presence_lock_held_nonproc", return_value=True),
                    patch("os.scandir", side_effect=_scandir_err),
                ):
                    for short_title in ("agy [§a1b2c3]", "agy [#a1b2c3d]"):
                        self.assertEqual(_resolve_title(short_title), (True, None))
                    handled_c, hit_c = _resolve_title("codex [#a1b2c3d9]")
                    self.assertTrue(handled_c)
                    self.assertIsNotNone(hit_c)
                    assert hit_c is not None
                    self.assertEqual((hit_c.cli, hit_c.session_id), ("codex", sid_codex))

            # 4. Confirmed released agy lock -> 6/7-char legitimately resolves unique Codex
            with (
                patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                patch.object(session_discovery, "is_agy_presence_lock_held_nonproc", return_value=False),
            ):
                handled_rel, hit_rel = _resolve_title("agy [§a1b2c3]")
                self.assertTrue(handled_rel)
                self.assertIsNotNone(hit_rel)
                assert hit_rel is not None
                self.assertEqual((hit_rel.cli, hit_rel.session_id), ("codex", sid_codex))

            # 5. Transient single-call presence dir os.stat() EIO between two colliding agy sessions
            #    MUST reject ambiguity whether the 1st or 2nd stat call fails (never select the survivor).
            cid_b = "a1b2c3d2-2222-4222-8222-222222222222"
            _write_agy_session(home, cid_b, str(proj), [("user", "agy B")])
            for fail_on_call in (1, 2):
                stat_calls = [0]

                def _stat_transient_eio(p, *a, _target=fail_on_call, _cnt=stat_calls, **kw):
                    if os.fspath(p) == str(pdir):
                        _cnt[0] += 1
                        if _cnt[0] == _target:
                            raise OSError(errno.EIO, "transient dir stat eio", os.fspath(p))
                    return real_stat(p, *a, **kw)

                with (
                    self.subTest(transient_stat_fail_call=fail_on_call),
                    patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                    patch.object(session_discovery, "is_agy_presence_lock_held_nonproc", return_value=True),
                    patch("os.stat", side_effect=_stat_transient_eio),
                ):
                    self.assertEqual(_resolve_title("agy [§a1b2c3]"), (True, None))
                    self.assertEqual(stat_calls[0], 2)

            # 6. Directory ELOOP / non-dir still classifies as invalid (not owner_unverified)
            def _stat_eloop_pdir(p, *a, **kw):
                if os.fspath(p) == str(pdir):
                    raise OSError(errno.ELOOP, "symlink loop", os.fspath(p))
                return real_stat(p, *a, **kw)

            with (
                patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                patch("os.stat", side_effect=_stat_eloop_pdir),
            ):
                self.assertEqual(
                    session_discovery._inspect_agy_root_meta(cid_a, home, missing_proc, owner_pid=0)[0],
                    "invalid",
                )

    @unittest.skipIf(os.name == "nt", "POSIX remote probe requires os.getuid / fcntl")
    def test_remote_real_short_title_cross_cli_scandir_fail_closed_posix(self) -> None:
        """Remote _resolve_remote_session fails closed on real 6/7-char titles when presence os.scandir raises."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proj = root / "proj"
            proj.mkdir()
            missing_proc = root / "no_proc"
            pdir = home / ".gemini" / "antigravity-cli" / "presence"

            cid_a = "a1b2c3d1-1111-4111-8111-111111111111"
            sid_codex = "a1b2c3d9-9999-4999-8999-999999999999"
            _write_agy_session(home, cid_a, str(proj), [("user", "agy A")])
            _write_codex_session(home, sid_codex, str(proj), [("user", "codex D9")])
            (pdir / ".hidden.lock").write_text("", encoding="utf-8")

            with patch.object(_remote_probe, "_probe_remote_tmux_active_pane", return_value=None):
                # 1. Baseline: both candidates alive -> 6/7-char rejected; 8-char resolves exact match
                with patch.object(_remote_probe, "_is_flock_held", return_value=True):
                    for short_title in ("agy [§a1b2c3]", "agy [#a1b2c3d]"):
                        self.assertEqual(
                            _remote_probe._resolve_remote_session({"title": short_title}, home, missing_proc, {}),
                            (None, "not_found"),
                        )
                    hit_a8, err_a8 = _remote_probe._resolve_remote_session(
                        {"title": "[agy:#a1b2c3d1]"}, home, missing_proc, {}
                    )
                    self.assertEqual(err_a8, "")
                    self.assertIsNotNone(hit_a8)
                    assert hit_a8 is not None
                    self.assertEqual((hit_a8["cli"], hit_a8["session_id"]), ("agy", cid_a))

                # 2. Underlying os.scandir(pdir) raises EACCES / EIO / EMFILE ->
                #    6/7-char real titles MUST fail closed and NEVER select Codex; 8-char Codex still hits.
                real_scandir = os.scandir
                for err_no in (errno.EACCES, errno.EIO, errno.EMFILE):
                    def _scandir_err(p=".", *a, _e=err_no, **kw):
                        if os.fspath(p) == str(pdir):
                            raise OSError(_e, "remote scandir err", os.fspath(p))
                        return real_scandir(p, *a, **kw)

                    with (
                        self.subTest(remote_scandir_errno=err_no),
                        patch.object(_remote_probe, "_is_flock_held", return_value=True),
                        patch("os.scandir", side_effect=_scandir_err),
                    ):
                        for short_title in ("agy [§a1b2c3]", "agy [#a1b2c3d]"):
                            self.assertEqual(
                                _remote_probe._resolve_remote_session({"title": short_title}, home, missing_proc, {}),
                                (None, "not_found"),
                            )
                        hit_c8, err_c8 = _remote_probe._resolve_remote_session(
                            {"title": "codex [#a1b2c3d9]"}, home, missing_proc, {}
                        )
                        self.assertEqual(err_c8, "")
                        self.assertIsNotNone(hit_c8)
                        assert hit_c8 is not None
                        self.assertEqual((hit_c8["cli"], hit_c8["session_id"]), ("codex", sid_codex))

                # 3. Raced ENOENT on os.scandir(pdir) or confirmed released agy lock -> resolves unique Codex
                def _scandir_enoent(p=".", *a, **kw):
                    if os.fspath(p) == str(pdir):
                        raise FileNotFoundError(errno.ENOENT, "vanished", os.fspath(p))
                    return real_scandir(p, *a, **kw)

                with (
                    patch.object(_remote_probe, "_is_flock_held", return_value=True),
                    patch("os.scandir", side_effect=_scandir_enoent),
                ):
                    hit_enoent, err_enoent = _remote_probe._resolve_remote_session(
                        {"title": "agy [§a1b2c3]"}, home, missing_proc, {}
                    )
                    self.assertEqual(err_enoent, "")
                    self.assertIsNotNone(hit_enoent)
                    assert hit_enoent is not None
                    self.assertEqual((hit_enoent["cli"], hit_enoent["session_id"]), ("codex", sid_codex))

                with patch.object(_remote_probe, "_is_flock_held", return_value=False):
                    hit_rel, err_rel = _remote_probe._resolve_remote_session(
                        {"title": "agy [§a1b2c3]"}, home, missing_proc, {}
                    )
                    self.assertEqual(err_rel, "")
                    self.assertIsNotNone(hit_rel)
                    assert hit_rel is not None
                    self.assertEqual((hit_rel["cli"], hit_rel["session_id"]), ("codex", sid_codex))


if __name__ == "__main__":
    unittest.main()
