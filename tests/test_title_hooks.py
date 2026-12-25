"""Unit tests for window title hooks (codex/claude/agy), integrations, and SessionTracker O(1) linkage."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

if os.name != "nt":
    import pty
    import termios
else:  # pragma: no cover - Windows lacks POSIX pty/termios
    pty = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import session_title as VST  # noqa: E402
from agent_voice_input.config import parse_toml  # noqa: E402
from agent_voice_input.integrate import AGY_HOOK_COMMAND, CLAUDE_HOOK_COMMAND  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402


def _read_pty_nonblocking(master_fd: int, sink: list[bytes]) -> bool:
    """Drain currently buffered PTY bytes into ``sink``; return True on slave EOF/hangup."""
    while True:
        try:
            data = os.read(master_fd, 4096)
        except BlockingIOError:
            return False
        except InterruptedError:
            continue
        except OSError as exc:
            if exc.errno in (errno.EIO, errno.ENXIO):
                return True
            raise
        if not data:
            return True
        sink.append(data)


def _drain_pty_master(master_fd: int) -> bytes:
    os.set_blocking(master_fd, False)
    chunks: list[bytes] = []
    while True:
        r, _, _ = select.select([master_fd], [], [], 0.05)
        if not r or _read_pty_nonblocking(master_fd, chunks):
            break
    return b"".join(chunks)


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    comm: str,
    ppid: int,
    psid: int,
    tty_nr: int = 0,
    cmdline: list[str] | tuple[str, ...] = (),
    cwd: str = "",
    fds: dict[str, str] | None = None,
) -> Path:
    pdir = proc_root / str(pid)
    (pdir / "fd").mkdir(parents=True, exist_ok=True)
    # Linux /proc/<pid>/stat format: pid (comm) state ppid pgrp session tty_nr ...
    stat_line = f"{pid} ({comm}) S {ppid} {psid} {psid} {tty_nr} 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n"
    (pdir / "stat").write_text(stat_line, encoding="utf-8")
    (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    if cmdline:
        (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in cmdline) + b"\x00")
    if cwd:
        os.symlink(cwd, pdir / "cwd")
    for fd_num, target in (fds or {}).items():
        os.symlink(target, pdir / "fd" / str(fd_num))
    return pdir


class TitleHooksAndLinkageTests(unittest.TestCase):
    def test_codex_integration_config_and_uuid_resolution(self) -> None:
        cfg_text = (REPO_ROOT / "integrations" / "codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn(
            'terminal_title = ["spinner", "project-name", "thread-title", "thread-id"]',
            cfg_text,
        )
        parsed = parse_toml(cfg_text)
        self.assertEqual(
            parsed["tui"]["terminal_title"],
            ["spinner", "project-name", "thread-title", "thread-id"],
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            uid = "0196c8e2-1234-7abc-9def-0123456789ab"
            roll_dir = home / ".codex" / "sessions" / "2026" / "11" / "13"
            roll_dir.mkdir(parents=True)
            roll_file = roll_dir / f"rollout-2026-11-13T22-00-00-{uid}.jsonl"
            roll_file.write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {"id": uid, "source": "cli", "cwd": "/tmp/proj"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=Path(td) / "no_proc")
            win_title = f"⠋ agent-voice-input · Wire session titles · {uid}"
            match = tracker.resolve_session(win_title)
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match.cli, "codex")
            self.assertEqual(match.session_id, uid)
            self.assertEqual(match.matched_by, "title_uuid")
            self.assertEqual(match.jsonl_path, str(roll_file))

    def test_integration_manifests_valid_and_executable(self) -> None:
        claude_cfg = json.loads(
            (REPO_ROOT / "integrations" / "claude" / "settings.hooks.json").read_text(encoding="utf-8")
        )
        hooks = claude_cfg["hooks"]
        for ev in ("SessionStart", "UserPromptSubmit", "Stop"):
            self.assertIn(ev, hooks)
            self.assertEqual(
                hooks[ev][0]["hooks"][0]["command"],
                CLAUDE_HOOK_COMMAND,
            )

        agy_hooks = json.loads(
            (REPO_ROOT / "integrations" / "gemini" / "hooks.json").read_text(encoding="utf-8")
        )
        vst_hook = agy_hooks["voice-session-title"]
        for ev in ("SessionStart", "PreInvocation", "Stop"):
            self.assertIsInstance(vst_hook[ev], list)
            self.assertNotIn("matcher", vst_hook[ev][0])
            self.assertEqual(
                vst_hook[ev][0]["command"],
                AGY_HOOK_COMMAND,
            )

        voice_title_sh = REPO_ROOT / "integrations" / "claude" / "voice-title.sh"
        self.assertTrue(voice_title_sh.is_file())
        self.assertTrue(os.access(voice_title_sh, os.X_OK))

    @unittest.skipIf(os.name == "nt", "POSIX fcntl/pty only")
    def test_agy_double_presence_lock_gate_pty_bypass_and_tracker_linkage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            rt = base / "rt"
            proc_root = base / "proc"
            presence_dir = home / ".gemini" / "antigravity-cli" / "presence"
            presence_dir.mkdir(parents=True)
            agy_stdout_log = base / "cli-redirected.log"
            agy_stdout_log.write_bytes(b"")

            root_cid = "0a23bc89-8e44-4dda-ac58-d11aba8434e6"
            sub_cid = "07e22ada-1111-4222-8333-444455556666"
            stale_cid = "deadbeef-9999-4888-a777-666655554444"

            root_lock = presence_dir / f"{root_cid}.lock"
            root_lock.write_text("", encoding="utf-8")
            stale_lock = presence_dir / f"{stale_cid}.lock"
            stale_lock.write_text("", encoding="utf-8")
            # sub_cid intentionally has NO presence lock file, matching real agy subagents.

            master_fd, slave_fd = pty.openpty()
            try:
                slave_name = os.ttyname(slave_fd)
                slave_rdev = os.stat(slave_fd).st_rdev
                proj_dir = home / "repos" / "demo-app"
                proj_dir.mkdir(parents=True)

                # Ancestor agy (PID 1000) holds root_lock on fd 7, fd 1 redirected to cli-redirected.log!
                _write_fake_proc(
                    proc_root,
                    1000,
                    comm="agy",
                    ppid=500,
                    psid=1000,
                    tty_nr=slave_rdev,
                    cmdline=["/usr/local/bin/agy"],
                    cwd=str(proj_dir),
                    fds={"0": slave_name, "1": str(agy_stdout_log), "7": str(root_lock)},
                )
                # Hook child (PID 1002 -> sh 1001 -> agy 1000)
                _write_fake_proc(proc_root, 1001, comm="sh", ppid=1000, psid=1000)
                _write_fake_proc(proc_root, 1002, comm="python3", ppid=1001, psid=1000)

                # 1. Background subagent inside the SAME agy process MUST be blocked
                ok_sub = VST.update_agy_session(
                    {"conversationId": sub_cid, "cwd": str(proj_dir)},
                    home=home,
                    proc_root=proc_root,
                    runtime_dir=rt,
                    start_pid=1002,
                )
                self.assertFalse(ok_sub)
                self.assertEqual(_drain_pty_master(master_fd), b"")

                # 2. Stale lock file on disk NOT held by agy fd MUST be blocked
                ok_stale = VST.update_agy_session(
                    {"conversationId": stale_cid, "cwd": str(proj_dir)},
                    home=home,
                    proc_root=proc_root,
                    runtime_dir=rt,
                    start_pid=1002,
                )
                self.assertFalse(ok_stale)
                self.assertEqual(_drain_pty_master(master_fd), b"")

                # 2b. Subagent transcript content (e.g. [agy-run]) MUST be blocked even if lock existed
                delegated_cid = "feedface-1234-4567-89ab-cdef01234567"
                delegated_lock = presence_dir / f"{delegated_cid}.lock"
                delegated_lock.write_text("", encoding="utf-8")
                delegated_log = (
                    home
                    / ".gemini"
                    / "antigravity-cli"
                    / "brain"
                    / delegated_cid
                    / ".system_generated"
                    / "logs"
                    / "transcript.jsonl"
                )
                delegated_log.parent.mkdir(parents=True)
                delegated_log.write_text(
                    json.dumps(
                        {
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>[agy-run] bounded task</USER_REQUEST>",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                _write_fake_proc(
                    proc_root,
                    2001,
                    comm="agy",
                    ppid=500,
                    psid=2001,
                    tty_nr=slave_rdev,
                    cmdline=["/usr/local/bin/agy"],
                    cwd=str(proj_dir),
                    fds={"7": str(delegated_lock)},
                )
                self.assertFalse(
                    VST.update_agy_session(
                        {"conversationId": delegated_cid, "cwd": str(proj_dir)},
                        home=home,
                        proc_root=proc_root,
                        runtime_dir=rt,
                        start_pid=2001,
                    )
                )

                # 3. Headless agy -p MUST be blocked
                _write_fake_proc(
                    proc_root,
                    2000,
                    comm="agy",
                    ppid=500,
                    psid=2000,
                    tty_nr=slave_rdev,
                    cmdline=["agy", "-p", "headless task"],
                    cwd=str(proj_dir),
                    fds={"7": str(root_lock)},
                )
                self.assertFalse(
                    VST.update_agy_session(
                        {"conversationId": root_cid, "cwd": str(proj_dir)},
                        home=home,
                        proc_root=proc_root,
                        runtime_dir=rt,
                        start_pid=2000,
                    )
                )
                self.assertEqual(_drain_pty_master(master_fd), b"")

                # 4. Active foreground root session succeeds, writes OSC 2 to pty, leaves fd/1 log untouched!
                ok_root = VST.update_agy_session(
                    {"conversationId": root_cid, "cwd": str(proj_dir)},
                    home=home,
                    proc_root=proc_root,
                    runtime_dir=rt,
                    start_pid=1002,
                )
                self.assertTrue(ok_root)
                pty_out = _drain_pty_master(master_fd).decode("utf-8")
                self.assertEqual(pty_out, "\033]2;agy [#0a23bc89] · demo-app\007")
                self.assertEqual(agy_stdout_log.read_bytes(), b"")

                reg_file = rt / "sessions" / "agy-0a23bc89.json"
                self.assertTrue(reg_file.is_file())
                self.assertEqual(stat.S_IMODE(os.stat(reg_file).st_mode), 0o600)

                # Verify SessionTracker O(1) resolution against the exact emitted window title
                tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=proc_root)
                match = tracker.resolve_session("agy [#0a23bc89] · demo-app")
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.cli, "agy")
                self.assertEqual(match.session_id, root_cid)
                self.assertEqual(match.matched_by, "registry")
            finally:
                os.close(master_fd)
                os.close(slave_fd)

    @unittest.skipIf(os.name == "nt", "POSIX fcntl/pty only")
    def test_agy_nonproc_flock_gate_and_cli_hook_stdout_json_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            rt = base / "rt"
            no_proc = base / "nonexistent_proc"
            presence_dir = home / ".gemini" / "antigravity-cli" / "presence"
            presence_dir.mkdir(parents=True)

            cid = "11223344-5566-4777-8899-aabbccddeeff"
            lock_file = presence_dir / f"{cid}.lock"
            lock_file.write_text("", encoding="utf-8")

            # Unlocked stale lock in non-/proc mode -> rejected
            self.assertFalse(
                VST.update_agy_session(
                    {"conversationId": cid, "cwd": str(home)},
                    home=home,
                    proc_root=no_proc,
                    runtime_dir=rt,
                    start_pid=1,
                )
            )

            # Actively LOCK_EX held in non-/proc mode -> accepted & registered
            import fcntl

            hold_fd = os.open(str(lock_file), os.O_RDWR)
            try:
                fcntl.flock(hold_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(
                    VST.update_agy_session(
                        {"conversationId": cid, "cwd": str(home)},
                        home=home,
                        proc_root=no_proc,
                        runtime_dir=rt,
                        start_pid=1,
                    )
                )
                self.assertTrue((rt / "sessions" / "agy-11223344.json").is_file())
            finally:
                os.close(hold_fd)

            # CLI subprocess execution: malformed JSON, empty input, or subagent payload ALWAYS emits '{}'
            bin_cli = str(REPO_ROOT / "bin" / "agent-voice-input")
            env = {
                **os.environ,
                "HOME": str(home),
                "XDG_RUNTIME_DIR": str(base),
                "PYTHONPATH": str(SRC_ROOT),
            }
            for cmd in (
                [bin_cli, "session-hook", "--cli", "agy"],
                [sys.executable, "-m", "agent_voice_input.session_title"],
            ):
                for raw_in in (
                    "",
                    "{bad json",
                    json.dumps({"conversationId": "99999999-0000-4000-8000-000000000000"}),
                ):
                    proc = subprocess.run(
                        cmd,
                        input=raw_in.encode("utf-8"),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0)
                    self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {})
                    self.assertNotIn(b"\x1b]2;", proc.stdout)

            # write_osc2 strictly refuses non-character files (e.g. redirected log files)
            reg_log = base / "regular.log"
            reg_log.write_bytes(b"")
            self.assertFalse(VST.write_osc2(str(reg_log), "agy · ~ [#11223344]"))
            self.assertEqual(reg_log.read_bytes(), b"")

    @unittest.skipIf(os.name == "nt", "POSIX fcntl/pty only")
    def test_claude_hook_wrapper_and_session_hook_e2e_with_pty_and_non_tty_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            xdg = base / "xdg"
            proj = home / "work" / "my-svc"
            proj.mkdir(parents=True)
            xdg.mkdir(parents=True)
            bin_dir = str(REPO_ROOT / "bin")
            env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in (
                    "AGENT_VOICE_INPUT_RUNTIME_DIR",
                    "VOICE_INPUT_RUNTIME_DIR",
                    "SSH_CONNECTION",
                    "SSH_CLIENT",
                    "SSH_TTY",
                    "AGENT_VOICE_INPUT_HOST_TAG",
                )
            }
            env.update(
                {
                    "HOME": str(home),
                    "XDG_RUNTIME_DIR": str(xdg),
                    "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                    "PYTHONPATH": str(SRC_ROOT),
                }
            )

            sid = "a1b2c3d4-5678-4abc-9def-0123456789ab"
            sub_sid = "f0e1d2c3-5678-4abc-9def-0123456789ab"
            hook_sh = str(REPO_ROOT / "integrations" / "claude" / "voice-title.sh")
            bin_cli = str(REPO_ROOT / "bin" / "agent-voice-input")

            def _run_with_fresh_pty(
                cmd: list[str], raw_payload: bytes, timeout_sec: float = 5.0
            ) -> tuple[subprocess.CompletedProcess[bytes], bytes]:
                fds = list(pty.openpty())  # [master_fd, slave_fd]
                proc: subprocess.Popen[bytes] | None = None
                pty_chunks: list[bytes] = []

                def _close_pty(idx: int) -> None:
                    if fds[idx] >= 0:
                        fd, fds[idx] = fds[idx], -1
                        os.close(fd)

                def _kill_and_reap() -> tuple[bytes, bytes]:
                    # Close master_fd first to unblock Darwin XNU ttywait() before SIGKILL.
                    _close_pty(0)
                    assert proc is not None
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    proc.kill()
                    return proc.communicate()

                try:
                    os.set_blocking(fds[0], False)
                    child_slave_fd = fds[1]

                    def _attach_ctty() -> None:
                        import fcntl

                        os.setsid()
                        fcntl.ioctl(child_slave_fd, termios.TIOCSCTTY, 0)

                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                        preexec_fn=_attach_ctty,
                        pass_fds=(child_slave_fd,),
                    )
                    _close_pty(1)
                    assert proc.stdin is not None
                    try:
                        proc.stdin.write(raw_payload)
                    except BrokenPipeError:
                        pass
                    finally:
                        try:
                            proc.stdin.close()
                        except BrokenPipeError:
                            pass
                        proc.stdin = None

                    deadline = time.monotonic() + timeout_sec
                    pty_eof = False
                    while proc.poll() is None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            out_b, err_b = _kill_and_reap()
                            raise subprocess.TimeoutExpired(
                                cmd, timeout_sec, output=out_b, stderr=err_b
                            )
                        if not pty_eof:
                            ready, _, _ = select.select([fds[0]], [], [], min(0.05, remaining))
                            if ready:
                                pty_eof = _read_pty_nonblocking(fds[0], pty_chunks)
                        else:
                            time.sleep(min(0.005, remaining))

                    while not pty_eof and fds[0] >= 0:
                        ready, _, _ = select.select([fds[0]], [], [], 0.05)
                        if not ready:
                            break
                        pty_eof = _read_pty_nonblocking(fds[0], pty_chunks)

                    out_b, err_b = proc.communicate(timeout=2)
                    return (
                        subprocess.CompletedProcess(cmd, proc.returncode, out_b, err_b),
                        b"".join(pty_chunks),
                    )
                finally:
                    _close_pty(1)
                    if proc is not None:
                        if proc.poll() is None:
                            _kill_and_reap()
                        for pipe in (proc.stdin, proc.stdout, proc.stderr):
                            if pipe is not None and not pipe.closed:
                                try:
                                    pipe.close()
                                except BrokenPipeError:
                                    pass
                    _close_pty(0)

            # 1. Run integrations/claude/voice-title.sh in an isolated session attached to a dedicated pty
            payload = json.dumps({"session_id": sid, "cwd": str(proj)}).encode("utf-8")
            proc, pty_bytes = _run_with_fresh_pty(["bash", hook_sh], payload)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, b"")
            self.assertEqual(pty_bytes.decode("utf-8"), "\033]2;claude [#a1b2c3d4] · my-svc\007")

            # 2. Subagent payload (agent_id set) MUST NOT emit OSC 2 or create registry
            sub_payload = json.dumps(
                {"session_id": sub_sid, "agent_id": "agent-xyz", "cwd": str(proj)}
            ).encode("utf-8")
            proc_sub, sub_pty_bytes = _run_with_fresh_pty(["bash", hook_sh], sub_payload)
            self.assertEqual(proc_sub.returncode, 0, proc_sub.stderr)
            self.assertEqual(sub_pty_bytes, b"")

            # 3. `agent-voice-input session-hook --cli auto` detects session_id and updates pty cleanly
            auto_in = json.dumps({"session_id": sid, "cwd": str(proj)}).encode("utf-8")
            proc_auto, auto_pty_bytes = _run_with_fresh_pty([bin_cli, "session-hook", "--cli", "auto"], auto_in)
            self.assertEqual(proc_auto.returncode, 0, proc_auto.stderr)
            self.assertEqual(proc_auto.stdout, b"")
            self.assertEqual(
                auto_pty_bytes.decode("utf-8"),
                "\033]2;claude [#a1b2c3d4] · my-svc\007",
            )

            # 4. Resolve the registered 0-message Claude session via SessionTracker
            rt_dir = xdg / "agent-voice-input"
            tracker = SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=base / "no_proc")
            match = tracker.resolve_session("claude [#a1b2c3d4] · my-svc")
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match.cli, "claude")
            self.assertEqual(match.session_id, sid)
            self.assertEqual(match.matched_by, "registry")

            # 5. Detached non-TTY fd/1 redirected to regular file -> safe no-op on OSC 2, zero escape leak
            out_file = base / "redirected_stdout.txt"
            for cmd, payload_obj in (
                (["bash", hook_sh], {"session_id": sid, "cwd": str(proj)}),
                ([bin_cli, "session-hook", "--cli", "claude"], {"session_id": sid, "cwd": str(proj)}),
                ([bin_cli, "session-hook", "--cli", "agy"], {"conversation_id": sid, "cwd": str(proj)}),
            ):
                r_p, w_p = os.pipe()
                os.write(w_p, json.dumps(payload_obj).encode("utf-8"))
                os.close(w_p)
                try:
                    with open(out_file, "wb") as outf:
                        rc = subprocess.run(
                            cmd,
                            stdin=r_p,
                            stdout=outf,
                            stderr=subprocess.PIPE,
                            env=env,
                            start_new_session=True,
                            timeout=5,
                            check=False,
                        ).returncode
                finally:
                    os.close(r_p)
                self.assertEqual(rc, 0)
                self.assertNotIn(b"\x1b]2;", out_file.read_bytes())

    @unittest.skipIf(os.name == "nt", "POSIX fcntl/pty only")
    def test_nonproc_ps_parent_chain_tty_discovery_and_headless_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            rt = base / "rt"
            no_proc = base / "nonexistent_proc"
            proj = home / "repos" / "voice-app"
            presence_dir = home / ".gemini" / "antigravity-cli" / "presence"
            proj.mkdir(parents=True)
            presence_dir.mkdir(parents=True)

            # 1. Real PTY OSC 2 emission across a multi-hop detached ps ancestor chain (non-/proc)
            master_fd, slave_fd = pty.openpty()
            try:
                os.set_blocking(master_fd, False)
                slave_name = os.ttyname(slave_fd)
                slave_short = slave_name[5:] if slave_name.startswith("/dev/") else slave_name

                ps_rows_pty: dict[int, str] = {
                    9010: f"9010 676 Ss {slave_short} login -fp dev\n",
                    9011: f"9011 9010 S {slave_short} -zsh\n",
                    9050: "9050 9011 S+ ?? node /opt/claude/versions/2.1.12 --resume\n",
                    9080: "9080 9050 Ss ?? /bin/sh -c agent-voice-input session-hook --cli claude\n",
                    9081: "9081 9080 S ?? python3 agent-voice-input session-hook --cli claude\n",
                }

                def fake_subproc_pty(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
                    self.assertIs(kwargs.get("stdin"), subprocess.DEVNULL)
                    exe = os.path.basename(cmd[0])
                    if exe == "ps" and "-p" in cmd:
                        pid_q = int(cmd[cmd.index("-p") + 1])
                        out = ps_rows_pty.get(pid_q, "")
                        return subprocess.CompletedProcess(cmd, 0 if out else 1, out.encode("utf-8"), b"")
                    if exe == "lsof":
                        return subprocess.CompletedProcess(cmd, 0, f"p9050\nn{proj}\n".encode("utf-8"), b"")
                    raise AssertionError(f"unexpected subprocess cmd: {cmd}")

                cl_sid = "12345678-aaaa-4bbb-8ccc-ddddeeeeffff"
                with mock.patch("agent_voice_input.session_discovery.subprocess.run", side_effect=fake_subproc_pty):
                    ok_cl = VST.update_claude_session(
                        {"session_id": cl_sid},
                        home=home,
                        proc_root=no_proc,
                        runtime_dir=rt,
                        start_pid=9081,
                    )
                self.assertTrue(ok_cl)
                pty_buf: list[bytes] = []
                _read_pty_nonblocking(master_fd, pty_buf)
                self.assertEqual(
                    b"".join(pty_buf).decode("utf-8"),
                    "\033]2;claude [#12345678] · voice-app\007",
                )
                cl_reg = json.loads((rt / "sessions" / "claude-12345678.json").read_text(encoding="utf-8"))
                self.assertEqual(cl_reg["tty"], slave_name)
                self.assertEqual(cl_reg["pid"], 9050)
                self.assertEqual(cl_reg["cwd"], str(proj))
            finally:
                os.close(master_fd)
                os.close(slave_fd)

            # 2. Deterministic /dev/ttys019 normalization + agy multi-hop walk + headless -p / --print blocking
            cid_ok = "abcdef12-3333-4444-8555-666677778888"
            cid_hl = "fedcba98-3333-4444-8555-666677778888"
            lock_ok = presence_dir / f"{cid_ok}.lock"
            lock_hl = presence_dir / f"{cid_hl}.lock"
            lock_ok.write_text("", encoding="utf-8")
            lock_hl.write_text("", encoding="utf-8")

            ps_rows_ttys: dict[int, str] = {
                7001: "7001 600 Ss ttys019 -zsh\n",
                # Interactive agy spawning hook in detached child chain without direct tty
                7100: "7100 7001 S+ ?? /Users/dev/.local/bin/agy\n",
                7101: "7101 7100 Ss ?? /bin/sh -c agent-voice-input session-hook --cli agy\n",
                7102: "7102 7101 S ?? python3 agent-voice-input session-hook --cli agy\n",
                # Headless agy -p invocation on same shell
                7200: "7200 7001 S+ ttys019 /Users/dev/.local/bin/agy -p summarize diff\n",
                7201: "7201 7200 S ?? python3 agent-voice-input session-hook --cli agy\n",
                # Headless claude -p and --print invocations (native & node wrapper)
                7300: "7300 7001 S+ ttys019 claude -p review changes\n",
                7301: "7301 7300 S ?? python3 agent-voice-input session-hook --cli claude\n",
                7400: "7400 7001 S+ ttys019 node /opt/claude/versions/2.1.9 --print check\n",
                7401: "7401 7400 S ?? python3 agent-voice-input session-hook --cli claude\n",
                # Detached non-agent session leader without tty (must stop at session boundary!)
                7500: "7500 7001 Ss ?? /bin/bash -c hook\n",
                7501: "7501 7500 S ?? python3 agent-voice-input\n",
                # Session-leader boundary guards against climbing into an outer host claude terminal:
                7600: "7600 600 S+ ttys019 claude\n",
                # (a) New interactive login/pty session leader WITH tty (Ss ttys025) stops immediately
                7601: "7601 7600 Ss ttys025 -zsh\n",
                7602: "7602 7601 S ttys025 python3 -m unittest\n",
                # (b) setsid() test runner WITHOUT tty (Ss ??) allows only 1 hop (7610), never reaching 7600
                7610: "7610 7600 S ?? python3 -m unittest\n",
                7611: "7611 7610 Ss ?? python3 hook_child\n",
            }
            osc2_calls: list[tuple[str, str]] = []

            def fake_subproc_ttys(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
                self.assertIs(kwargs.get("stdin"), subprocess.DEVNULL)
                exe = os.path.basename(cmd[0])
                if exe == "ps" and "-p" in cmd:
                    pid_q = int(cmd[cmd.index("-p") + 1])
                    out = ps_rows_ttys.get(pid_q, "")
                    return subprocess.CompletedProcess(cmd, 0 if out else 1, out.encode("utf-8"), b"")
                if exe == "lsof":
                    return subprocess.CompletedProcess(cmd, 0, f"p7100\nn{proj}\n".encode("utf-8"), b"")
                raise AssertionError(f"unexpected subprocess cmd: {cmd}")

            import fcntl

            fd_ok = os.open(str(lock_ok), os.O_RDWR)
            fd_hl = os.open(str(lock_hl), os.O_RDWR)
            try:
                fcntl.flock(fd_ok, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd_hl, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with mock.patch(
                    "agent_voice_input.session_discovery.subprocess.run", side_effect=fake_subproc_ttys
                ), mock.patch(
                    "agent_voice_input.session_title.write_osc2",
                    side_effect=lambda t, s: osc2_calls.append((t, s)) or bool(t),
                ):
                    # Interactive agy succeeds, normalizes ttys019 -> /dev/ttys019
                    self.assertTrue(
                        VST.update_agy_session(
                            {"conversationId": cid_ok},
                            home=home,
                            proc_root=no_proc,
                            runtime_dir=rt,
                            start_pid=7102,
                        )
                    )
                    agy_reg = json.loads((rt / "sessions" / "agy-abcdef12.json").read_text(encoding="utf-8"))
                    self.assertEqual(agy_reg["tty"], "/dev/ttys019")
                    self.assertEqual(agy_reg["pid"], 7100)
                    self.assertEqual(agy_reg["cwd"], str(proj))
                    self.assertEqual(osc2_calls[-1], ("/dev/ttys019", "agy [#abcdef12] · voice-app"))

                    # Headless agy -p blocked even when presence lock is held!
                    before_n = len(osc2_calls)
                    self.assertFalse(
                        VST.update_agy_session(
                            {"conversationId": cid_hl, "cwd": str(proj)},
                            home=home,
                            proc_root=no_proc,
                            runtime_dir=rt,
                            start_pid=7201,
                        )
                    )
                    self.assertFalse((rt / "sessions" / "agy-fedcba98.json").exists())
                    self.assertEqual(len(osc2_calls), before_n)

                    # Headless claude -p & node claude --print blocked!
                    for bad_sid, bad_pid in (
                        ("88880001-1111-4222-8333-444455556666", 7301),
                        ("88880002-1111-4222-8333-444455556666", 7401),
                    ):
                        self.assertFalse(
                            VST.update_claude_session(
                                {"session_id": bad_sid, "cwd": str(proj)},
                                home=home,
                                proc_root=no_proc,
                                runtime_dir=rt,
                                start_pid=bad_pid,
                            )
                        )
                        self.assertFalse((rt / "sessions" / f"claude-{bad_sid[:8]}.json").exists())
                    self.assertEqual(len(osc2_calls), before_n)

                    # Detached session leader (7500 Ss ??) does not leak across session boundary to 7001 ttys019
                    self.assertEqual(VST._find_tty(7501, no_proc), "")

                    # Session-leader boundary in _walk_ancestor (non-/proc):
                    # (a) Ss ttys025 stops immediately; (b) Ss ?? stops after 1 hop without hitting outer claude (7600)
                    for child_pid in (7602, 7611):
                        self.assertEqual(VST._find_ancestor_cli(child_pid, no_proc, "claude"), (0, []))

            finally:
                os.close(fd_ok)
                os.close(fd_hl)

            # 3. Mock /proc _walk_ancestor session-leader boundary check (has_tty stops immediately; no_tty stops after 1 hop)
            proc_sl = base / "proc_sl"
            _write_fake_proc(proc_sl, 8000, ppid=1, psid=8000, tty_nr=34816, comm="claude", cmdline=["claude"])
            # (a) New session leader WITH tty (8010 == psid 8010, tty_nr > 0) -> stops at 8010
            _write_fake_proc(proc_sl, 8010, ppid=8000, psid=8010, tty_nr=34817, comm="zsh", cmdline=["-zsh"])
            _write_fake_proc(proc_sl, 8011, ppid=8010, psid=8010, tty_nr=34817, comm="python3", cmdline=["python3", "-m", "unittest"])
            # (b) setsid() session leader WITHOUT tty (8021 == psid 8021, tty_nr == 0) -> 1 hop checks 8020, stops before 8000
            _write_fake_proc(proc_sl, 8020, ppid=8000, psid=8000, tty_nr=0, comm="python3", cmdline=["python3", "-m", "unittest"])
            _write_fake_proc(proc_sl, 8021, ppid=8020, psid=8021, tty_nr=0, comm="python3", cmdline=["python3", "hook"])
            # (c) Direct setsid() hook spawned by claude (8030 == psid 8030, tty_nr == 0, ppid == 8000) -> 1 hop hits 8000!
            _write_fake_proc(proc_sl, 8030, ppid=8000, psid=8030, tty_nr=0, comm="sh", cmdline=["/bin/sh", "-c", "hook"])
            self.assertEqual(VST._find_ancestor_cli(8011, proc_sl, "claude"), (0, []))
            self.assertEqual(VST._find_ancestor_cli(8021, proc_sl, "claude"), (0, []))
            self.assertEqual(VST._find_ancestor_cli(8030, proc_sl, "claude")[0], 8000)

    def test_short_cwd_basename_and_title_sanitization_truncation(self) -> None:
        # _short_cwd: roots vs basenames
        self.assertEqual(VST._short_cwd("", "/Users/alice"), "~")
        self.assertEqual(VST._short_cwd("~", "/Users/alice"), "~")
        self.assertEqual(VST._short_cwd("/Users/alice", "/Users/alice"), "~")
        self.assertEqual(VST._short_cwd("/Users/alice/", "/Users/alice"), "~")
        self.assertEqual(VST._short_cwd("/", "/Users/alice"), "/")
        self.assertEqual(VST._short_cwd("///", "/Users/alice"), "/")
        self.assertEqual(VST._short_cwd("/Users/alice/repos/agent-voice-input", "/Users/alice"), "agent-voice-input")
        self.assertEqual(VST._short_cwd("/Users/alice/a/b/myrepo", "/Users/alice"), "myrepo")
        self.assertEqual(VST._short_cwd("~/repos/myrepo", "/Users/alice"), "myrepo")
        self.assertEqual(VST._short_cwd(r"C:\Users\Alice", r"C:\Users\Alice"), "~")
        self.assertEqual(VST._short_cwd(r"C:\\", r"C:\Users\Alice"), "C:/")
        self.assertEqual(VST._short_cwd("C:/", r"C:\Users\Alice"), "C:/")
        self.assertEqual(VST._short_cwd("C:", r"C:\Users\Alice"), "C:/")
        self.assertEqual(VST._short_cwd(r"C:\Users\u\repos\myrepo", r"C:\Users\u"), "myrepo")
        self.assertEqual(VST._short_cwd(r"C:\repos\中文项目", r"C:\Users\u"), "中文项目")
        # Directory name containing injection brackets/middots is sanitized
        self.assertEqual(VST._short_cwd("/tmp/repo-[#deadbeef]·[@evil]", "/Users/alice"), "repo-(#deadbeef)-(@evil)")

        # _sanitize_title_segment: control chars, whitespace folding, metachar neutralization, 36-char truncation
        self.assertEqual(VST._sanitize_title_segment(""), "")
        self.assertEqual(VST._sanitize_title_segment("   \x00\x07\x1b\x7f\x9f  "), "")
        self.assertEqual(
            VST._sanitize_title_segment("Fix\t\n  [#deadbeef] · [@evil] · [@ok"),
            "Fix (#deadbeef) - (@evil) - (@ok",
        )
        self.assertEqual(
            VST._sanitize_title_segment("Fix [@unclosed"),
            "Fix (@unclosed",
        )
        # Exactly 36 chars stays intact
        s36 = "a" * 36
        self.assertEqual(VST._sanitize_title_segment(s36), s36)
        # 37 chars truncates to 35 + '…' (total 36 chars)
        s37 = "a" * 37
        out37 = VST._sanitize_title_segment(s37)
        self.assertEqual(len(out37), 36)
        self.assertEqual(out37, "a" * 35 + "…")
        # Trailing space before truncation point is stripped before appending '…'
        out_sp = VST._sanitize_title_segment("a" * 34 + " bcdef")
        self.assertEqual(out_sp, "a" * 34 + "…")
        # Single-char max_chars edge
        self.assertEqual(VST._sanitize_title_segment("hello", max_chars=1), "h")

    def test_agy_pbtxt_title_reading_and_security_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ann_dir = home / ".gemini" / "antigravity-cli" / "annotations"
            ann_dir.mkdir(parents=True)
            cid = "a1b2c3d4-1111-4222-8333-444455556666"
            pb = ann_dir / f"{cid}.pbtxt"

            # 1. Missing file -> silent ""
            self.assertEqual(VST._read_agy_session_title(home, cid), "")

            # 2. Real agy format: inline UTF-8 Chinese + sibling message fields
            pb.write_bytes(
                'title:"读取交接书并准备就绪"  last_user_view_time:{seconds:1798201795  nanos:10986000}  marked_as_unread:false'.encode("utf-8")
            )
            self.assertEqual(VST._read_agy_session_title(home, cid), "读取交接书并准备就绪")

            # 3. Protobuf escapes: octal UTF-8 bytes, hex, unicode, quotes, backslash, newline, tab, adjacent literals, comments, nested title ignored
            pb.write_bytes(
                b'# title: "commented out"\n'
                b'nested { title: "nested-ignored" }\n'
                b'note: "title: \\"inside-string\\""\n'
                b'title: "\\350\\257\\273\\345\\217\\226" " \\"A\\\\B\\"\\t\\n\\x21\\u4e2d\\U00006587"\n'
            )
            self.assertEqual(VST._read_agy_session_title(home, cid), '读取 "A\\B"\t\n!中文')

            # 4. Rename (later top-level title overwrites earlier) & single-quoted literal
            pb.write_bytes(b"title: 'First'\ntitle: 'Renamed Session'\n")
            self.assertEqual(VST._read_agy_session_title(home, cid), "Renamed Session")

            # 4b. UTF-16 \u surrogate pairs merge to full code point; isolated surrogates degrade consistently to U+FFFD
            pb.write_bytes(b'title: "\\uD83D\\uDE80 launch"\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "\U0001f680 launch")
            pb.write_bytes(b'title: "\\U0001F680 launch"\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "\U0001f680 launch")
            pb.write_bytes(b'title: "\\uD83D launch"\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "\ufffd launch")
            pb.write_bytes(b'title: "\\uDE80 launch"\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "\ufffd launch")
            pb.write_bytes(b'title: "\\uD83D\\u4e2d"\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "\ufffd中")
            pb.write_bytes(b'title: "\\uD83D\\uD83D\\uDE80"\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "\ufffd\U0001f680")
            pb.write_bytes(b'title: "\\U0000D83D"\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "\ufffd")
            pb.write_bytes(b'title: "\\uD83D\\uZZZZ"\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "")

            # 5. Malformed / unterminated pbtxt degrades silently
            pb.write_bytes(b'title: "unterminated\n')
            self.assertEqual(VST._read_agy_session_title(home, cid), "")
            pb.write_bytes(b'title: "\\xZZ"')
            self.assertEqual(VST._read_agy_session_title(home, cid), "")
            pb.write_bytes(b'title: "\\u12"')
            self.assertEqual(VST._read_agy_session_title(home, cid), "")
            pb.write_bytes(b'title: "\\uZZZZ"')
            self.assertEqual(VST._read_agy_session_title(home, cid), "")
            pb.write_bytes(b'title: "\\q"')
            self.assertEqual(VST._read_agy_session_title(home, cid), "q")

            # 6. Oversized (> 64 KiB) rejected
            pb.write_bytes(b'title: "ok"\n' + b" " * 70000)
            self.assertEqual(VST._read_agy_session_title(home, cid), "")

            # 7. Path traversal / bad cid rejected
            for bad_cid in ("", "../evil", "a1b2c3d4/../../etc/passwd", "a1b2c3d4\\foo", "not-hex-cid"):
                self.assertEqual(VST._read_agy_session_title(home, bad_cid), "", msg=bad_cid)

            if os.name != "nt":
                # 8. Symlinked pbtxt file and symlinked annotations dir rejected
                secret = home / "secret.pbtxt"
                secret.write_text('title: "LEAKED"\n', encoding="utf-8")
                pb.unlink()
                os.symlink(secret, pb)
                self.assertEqual(VST._read_agy_session_title(home, cid), "")
                pb.unlink()
            else:
                pb.unlink()

            # Non-regular pbtxt (directory) rejected
            pb.mkdir()
            self.assertEqual(VST._read_agy_session_title(home, cid), "")
            pb.rmdir()

            if os.name != "nt":
                # Symlinked annotations directory rejected
                ann_dir.rmdir()
                real_ann = home / "real_ann"
                real_ann.mkdir()
                (real_ann / f"{cid}.pbtxt").write_text('title: "SYMLINK_DIR"\n', encoding="utf-8")
                os.symlink(real_ann, ann_dir)
                self.assertEqual(VST._read_agy_session_title(home, cid), "")

    def test_claude_jsonl_reverse_chunk_title_reading_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tp = root / "sess.jsonl"

            # 1. Missing / empty / UNC path -> silent ""
            self.assertEqual(VST._read_claude_session_title(""), "")
            self.assertEqual(VST._read_claude_session_title(str(tp)), "")
            self.assertEqual(VST._read_claude_session_title(r"\\server\share\sess.jsonl"), "")
            tp.write_bytes(b"")
            self.assertEqual(VST._read_claude_session_title(str(tp)), "")

            # 2. Fallback to latest ai-title when no custom-title exists, skipping bad JSON lines
            tp.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}),
                        json.dumps({"type": "ai-title", "aiTitle": "First AI Title"}),
                        "{broken json with ai-title and custom-title",
                        json.dumps(["not-a-dict-ai-title"]),
                        json.dumps({"type": "ai-title", "aiTitle": "Latest AI Title"}),
                        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "ok"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(VST._read_claude_session_title(str(tp)), "Latest AI Title")

            # 3. custom-title overrides later ai-title; multiple /rename picks the latest custom-title
            tp.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "ai-title", "aiTitle": "Auto Title"}),
                        json.dumps({"type": "custom-title", "customTitle": "First Rename"}),
                        json.dumps({"type": "custom-title", "customTitle": "Second Rename"}),
                        json.dumps({"type": "ai-title", "aiTitle": "Later AI Title"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(VST._read_claude_session_title(str(tp)), "Second Rename")

            # 4. Line split directly across a 64 KiB chunk boundary mid-UTF-8 multibyte character
            title_rec = (
                json.dumps({"type": "custom-title", "customTitle": "跨块边界标题"}, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            target_char = "边".encode("utf-8")  # 3-byte UTF-8 sequence
            self.assertEqual(len(target_char), 3)
            char_pos_in_rec = title_rec.index(target_char)
            # Place EOF - 65536 on byte index 1 (a UTF-8 continuation byte) of "边"
            rec_bytes_after_split = len(title_rec) - (char_pos_in_rec + 1)
            tail_target_len = 65536 - rec_bytes_after_split
            pad_line = (json.dumps({"type": "assistant", "text": "x" * 1000}) + "\n").encode("utf-8")
            n_pads = (tail_target_len - 100) // len(pad_line)
            tail_chunks = pad_line * n_pads
            rem = tail_target_len - len(tail_chunks)
            spacer_prefix = b'{"type":"assistant","text":"'
            spacer_suffix = b'"}\n'
            spacer = spacer_prefix + (b"y" * (rem - len(spacer_prefix) - len(spacer_suffix))) + spacer_suffix
            self.assertEqual(len(spacer) + len(tail_chunks), tail_target_len)
            raw_jsonl = b'{"type":"user","text":"head"}\n' + title_rec + spacer + tail_chunks
            tp.write_bytes(raw_jsonl)
            split_pos = len(raw_jsonl) - 65536
            self.assertGreater(split_pos, 0)
            self.assertEqual(raw_jsonl[split_pos - 1 : split_pos + 2], target_char)
            self.assertEqual(raw_jsonl[split_pos] & 0xC0, 0x80)
            self.assertEqual(VST._read_claude_session_title(str(tp)), "跨块边界标题")

            # 5. Title beyond 4 MiB scan budget is NOT scanned (bounded)
            early_title = (json.dumps({"type": "custom-title", "customTitle": "Too Old"}) + "\n").encode("utf-8")
            big_filler = (b'{"type":"assistant","text":"' + b"z" * 4000 + b'"}\n') * 1100  # ~4.4 MiB
            tp.write_bytes(early_title + big_filler)
            self.assertEqual(VST._read_claude_session_title(str(tp)), "")
            # Also verify custom small budget parameter hits exact floor truncation safely
            self.assertEqual(VST._read_claude_session_title(str(tp), chunk_bytes=512, max_scan_bytes=1024), "")

            if os.name != "nt":
                # 6. Symlinked transcript_path rejected
                real_tp = root / "real.jsonl"
                real_tp.write_text(json.dumps({"type": "custom-title", "customTitle": "LEAK"}) + "\n", encoding="utf-8")
                sym_tp = root / "sym.jsonl"
                os.symlink(real_tp, sym_tp)
                self.assertEqual(VST._read_claude_session_title(str(sym_tp)), "")

    def test_end_to_end_session_title_emission_and_parser_parity(self) -> None:
        from agent_voice_input.remote_foreground import detect_remote_foreground, parse_window_host_tag
        from agent_voice_input.session_model import parse_window_title_hint

        if os.name != "nt":
            with tempfile.TemporaryDirectory() as td:
                base = Path(td)
                home = base / "home"
                rt = base / "rt"
                proc_root = base / "proc"
                proj = home / "repos" / "agent-voice-input"
                proj.mkdir(parents=True)

                # 1. AGY emits title with sanitized .pbtxt snippet
                cid = "a1b2c3d4-1111-4222-8333-444455556666"
                pres = home / ".gemini" / "antigravity-cli" / "presence"
                ann = home / ".gemini" / "antigravity-cli" / "annotations"
                pres.mkdir(parents=True)
                ann.mkdir(parents=True)
                lock_f = pres / f"{cid}.lock"
                lock_f.write_text("", encoding="utf-8")
                (ann / f"{cid}.pbtxt").write_bytes(
                    'title:"修复 [hook] · [@evil] 终端标题"'.encode("utf-8")
                )
                osc_emitted: list[str] = []
                _write_fake_proc(
                    proc_root,
                    3000,
                    comm="agy",
                    ppid=500,
                    psid=3000,
                    tty_nr=0,
                    cmdline=["agy"],
                    cwd=str(proj),
                    fds={"7": str(lock_f)},
                )
                with mock.patch.object(VST, "write_osc2", side_effect=lambda _t, s: osc_emitted.append(s) or True):
                    ok = VST.update_agy_session(
                        {"conversationId": cid, "cwd": str(proj)},
                        home=home,
                        proc_root=proc_root,
                        runtime_dir=rt,
                        start_pid=3000,
                        env={"HOME": str(home)},
                    )
                self.assertTrue(ok)
                agy_title = osc_emitted[-1]
                self.assertEqual(agy_title, "agy [#a1b2c3d4] · agent-voice-input · 修复 (hook) - (@evil) 终端标题")
                # Neutralized [@evil] must NEVER trigger remote host tag or malformed bracket detection
                self.assertEqual(parse_window_host_tag(agy_title), (None, False, False))
                h_agy = parse_window_title_hint(agy_title)
                self.assertIsNotNone(h_agy)
                assert h_agy is not None
                self.assertEqual(h_agy.cli, "agy")
                self.assertEqual(h_agy.session_token, "a1b2c3d4")
                self.assertTrue(h_agy.structured_cli_prefix)
                self.assertIsNone(h_agy.host_tag)
                self.assertFalse(h_agy.host_tag_ambiguous)

                # 2. Claude emits title with latest custom-title over SSH host tag
                sid = "b2c3d4e5-1111-4222-8333-444455556666"
                cl_tp = home / ".claude" / "projects" / "demo" / f"{sid}.jsonl"
                cl_tp.parent.mkdir(parents=True)
                cl_tp.write_text(
                    "\n".join(
                        [
                            json.dumps({"sessionId": sid, "cwd": str(proj), "type": "user", "message": {"role": "user", "content": "hi"}}),
                            json.dumps({"type": "ai-title", "aiTitle": "Auto summary"}),
                            json.dumps({"type": "custom-title", "customTitle": "Fix agy [#deadbeef] hook"}),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                _write_fake_proc(
                    proc_root,
                    3100,
                    comm="claude",
                    ppid=500,
                    psid=3100,
                    tty_nr=0,
                    cmdline=["claude"],
                    cwd=str(proj),
                )
                with mock.patch.object(VST, "write_osc2", side_effect=lambda _t, s: osc_emitted.append(s) or True):
                    ok_cl = VST.update_claude_session(
                        {"session_id": sid, "cwd": str(proj), "transcript_path": str(cl_tp)},
                        home=home,
                        proc_root=proc_root,
                        runtime_dir=rt,
                        start_pid=3100,
                        env={"HOME": str(home), "SSH_CONNECTION": "1 2 3 4", "HOSTNAME": "devbox.lan"},
                    )
                self.assertTrue(ok_cl)
                cl_title = osc_emitted[-1]
                self.assertEqual(cl_title, "claude [#b2c3d4e5] · agent-voice-input · Fix agy (#deadbeef) hook [@devbox]")
                h_cl = parse_window_title_hint(cl_title)
                self.assertIsNotNone(h_cl)
                assert h_cl is not None
                # Leading structured CLI wins even when "agy" appears in session title; [#deadbeef] was neutralized
                self.assertEqual(h_cl.cli, "claude")
                self.assertEqual(h_cl.session_token, "b2c3d4e5")
                self.assertEqual(h_cl.host_tag, "devbox")
                self.assertFalse(h_cl.host_tag_ambiguous)

        # 3. _MIDDOT_CWD_RE tightened: only inspects the first segment after the first `·`
        rf_custom = detect_remote_foreground(
            "claude [#a1b2c3d4] · ~/repos/foo · 会话标题 [@devbox]",
            local_hostnames=("localpc",),
        )
        self.assertTrue(rf_custom.is_remote)
        self.assertEqual(rf_custom.host_candidate, "devbox")
        self.assertEqual(rf_custom.cwd_hint, "~/repos/foo")

        rf_legacy = detect_remote_foreground(
            "claude · ~/repos/svc-alpha [#a1b2c3d4] [@devbox]",
            local_hostnames=("localpc",),
        )
        self.assertTrue(rf_legacy.is_remote)
        self.assertEqual(rf_legacy.host_candidate, "devbox")
        self.assertEqual(rf_legacy.cwd_hint, "~/repos/svc-alpha")

        rf_abs = detect_remote_foreground(
            "agy [#a1b2c3d4] · /srv/app · Deploy v2 [@devbox]",
            local_hostnames=("localpc",),
        )
        self.assertEqual(rf_abs.cwd_hint, "/srv/app")

        rf_base = detect_remote_foreground(
            "agy [#a1b2c3d4] · agent-voice-input · 会话标题 [@devbox]",
            local_hostnames=("localpc",),
        )
        self.assertTrue(rf_base.is_remote)
        self.assertEqual(rf_base.host_candidate, "devbox")
        self.assertEqual(rf_base.cwd_hint, "")

        # Second-segment session titles starting with `/` or `~/` must NEVER become cwd_hint
        for bad_title in (
            "claude [#a1b2c3d4] · demo · /rename 失效 [@devbox]",
            "claude [#a1b2c3d4] · demo · ~/other [@devbox]",
            "claude [#a1b2c3d4] · ~foo · /bar [@devbox]",
        ):
            rf_no_cwd = detect_remote_foreground(bad_title, local_hostnames=("localpc",))
            self.assertTrue(rf_no_cwd.is_remote, msg=bad_title)
            self.assertEqual(rf_no_cwd.host_candidate, "devbox", msg=bad_title)
            self.assertEqual(rf_no_cwd.cwd_hint, "", msg=bad_title)

        # 4. Ghostty JXA extractTitleSessionToken parity (real osascript on macOS)
        if sys.platform == "darwin" and shutil.which("osascript"):
            from agent_voice_input import platform_macos as PM

            jxa_src = PM._GHOSTTY_INPUT_SCRIPT
            fn_end = jxa_src.index("function run(")
            helper_js = jxa_src[:fn_end]
            probe_js = (
                helper_js
                + "\nfunction run(argv) {\n"
                + "  var samples = [\n"
                + '    "agy [#a1b2c3d4] \\u00b7 agent-voice-input \\u00b7 \\u4f1a\\u8bdd\\u6807\\u9898",\n'
                + '    "claude [#b2c3d4e5] \\u00b7 agent-voice-input \\u00b7 Fix agy (#deadbeef) hook [@devbox]"\n'
                + "  ];\n"
                + "  return JSON.stringify(samples.map(extractTitleSessionToken));\n"
                + "}\n"
            )
            proc = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", probe_js],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"osascript failed (rc={proc.returncode}): {proc.stderr.decode('utf-8', errors='replace')}",
            )
            self.assertEqual(json.loads(proc.stdout.decode("utf-8").strip()), ["a1b2c3d4", "b2c3d4e5"])

    def test_session_title_isolated_from_remote_and_ide_heuristics_and_tmux_pane_guard(self) -> None:
        import time

        from agent_voice_input import _remote_probe as rp_mod
        from agent_voice_input.app_scope import is_remote_ide_window, strip_managed_hook_session_title
        from agent_voice_input.remote_foreground import _MIDDOT_CWD_RE, detect_remote_foreground

        class _Win:
            def __init__(self, process: str = "", bundle_id: str = "", title: str = "", document: str = "") -> None:
                self.process = process
                self.bundle_id = bundle_id
                self.title = title
                self.document = document

        # 1. Helper direct unit checks
        self.assertEqual(strip_managed_hook_session_title(""), "")
        self.assertEqual(strip_managed_hook_session_title("plain title"), "plain title")
        self.assertEqual(
            strip_managed_hook_session_title("claude · ~/repos/svc-alpha [#a1b2c3d4] [@devbox]"),
            "claude · ~/repos/svc-alpha [#a1b2c3d4] [@devbox]",
        )
        self.assertEqual(
            strip_managed_hook_session_title("claude [#a1b2c3d4] · demo"),
            "claude [#a1b2c3d4] · demo",
        )
        self.assertEqual(
            strip_managed_hook_session_title('claude [#a1b2c3d4] · demo · 修复 "ssh devbox"'),
            "claude [#a1b2c3d4] · demo",
        )
        self.assertEqual(
            strip_managed_hook_session_title('claude [#a1b2c3d4] · demo · 修复 "ssh devbox" [@prod]'),
            "claude [#a1b2c3d4] · demo [@prod]",
        )
        self.assertEqual(
            strip_managed_hook_session_title('0:0.0 "claude [#a1b2c3d4] · demo · 修复 "ssh devbox""'),
            '0:0.0 "claude [#a1b2c3d4] · demo"',
        )
        self.assertEqual(
            strip_managed_hook_session_title('tmux: claude [#a1b2c3d4] · demo · 修复 "ssh devbox"'),
            "tmux: claude [#a1b2c3d4] · demo",
        )
        self.assertEqual(
            strip_managed_hook_session_title("tmux: agy [#a1b2c3d4] · demo · 修复 ssh:// 地址 [@devbox]"),
            "tmux: agy [#a1b2c3d4] · demo [@devbox]",
        )
        self.assertIsNone(_MIDDOT_CWD_RE.match("tmux: claude [#a1b2c3d4] · demo · /rename"))

        # 2. Local structured hook titles with ssh/ssh:// text must NOT trigger remote or remote-IDE detection
        for local_title in (
            'claude [#a1b2c3d4] · demo · 修复 "ssh devbox"',
            'agy [#a1b2c3d4] · demo · 修复 "ssh devbox"',
            "claude [#a1b2c3d4] · demo · 修复 ssh:// 地址",
            "claude [#a1b2c3d4] · demo · 调试 vscode-remote://ssh-remote+box",
            '0:0.0 "claude [#a1b2c3d4] · demo · 修复 "ssh devbox""',
            'tmux: claude [#a1b2c3d4] · demo · 修复 "ssh devbox"',
            '[0:1] agy [#a1b2c3d4] · demo · 修复 "ssh devbox"',
        ):
            self.assertFalse(
                is_remote_ide_window(_Win(process="Ghostty", title=local_title)),
                msg=local_title,
            )
            rf = detect_remote_foreground(local_title, window_process="Ghostty", local_hostnames=("localpc",))
            self.assertFalse(rf.is_remote, msg=f"{local_title} -> {rf}")

        # 2b. Linear-time guard: 1,000-char single-middot whitespace title must finish well under 50ms
        long_prefix = "claude [#a1b2c3d4] · "
        long_title = long_prefix + (" " * (1000 - len(long_prefix) - 1)) + "x"
        self.assertEqual(len(long_title), 1000)
        t0 = time.perf_counter()
        self.assertEqual(strip_managed_hook_session_title(long_title), long_title)
        rf_long = detect_remote_foreground(long_title, window_process="Ghostty", local_hostnames=("localpc",))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertFalse(rf_long.is_remote)
        self.assertLess(elapsed_ms, 50.0, msg=f"ReDoS regression: {elapsed_ms:.2f}ms for 1000-char title")

        # 3. Positive controls: real [@prod], real SSH process, real remote IDE, and non-hook tmux ssh titles
        rf_prod = detect_remote_foreground(
            'claude [#a1b2c3d4] · demo · 修复 "ssh devbox" [@prod]',
            window_process="Ghostty",
            local_hostnames=("localpc",),
        )
        self.assertTrue(rf_prod.is_remote)
        self.assertEqual(rf_prod.host_candidate, "prod")
        self.assertEqual(rf_prod.reason, "host_tag")
        self.assertFalse(rf_prod.ide_remote_only)

        rf_prod_uri = detect_remote_foreground(
            "claude [#a1b2c3d4] · demo · 修复 ssh:// 地址 [@prod]",
            window_process="Ghostty",
            local_hostnames=("localpc",),
        )
        self.assertTrue(rf_prod_uri.is_remote)
        self.assertEqual(rf_prod_uri.host_candidate, "prod")
        self.assertEqual(rf_prod_uri.reason, "host_tag")
        self.assertFalse(rf_prod_uri.ide_remote_only)

        rf_tmux_devbox = detect_remote_foreground(
            "tmux: agy [#a1b2c3d4] · demo · 修复 ssh:// 地址 [@devbox]",
            window_process="Ghostty",
            local_hostnames=("localpc",),
        )
        self.assertTrue(rf_tmux_devbox.is_remote)
        self.assertEqual(rf_tmux_devbox.host_candidate, "devbox")
        self.assertEqual(rf_tmux_devbox.reason, "host_tag")
        self.assertFalse(rf_tmux_devbox.ide_remote_only)

        rf_proc = detect_remote_foreground(
            'claude [#a1b2c3d4] · demo · 修复 "ssh devbox"',
            window_process="Ghostty",
            local_hostnames=("localpc",),
            ssh_proc_host="devbox",
        )
        self.assertTrue(rf_proc.is_remote)
        self.assertEqual(rf_proc.host_candidate, "devbox")
        self.assertEqual(rf_proc.reason, "local_ssh_proc")

        rf_nonhook_ssh = detect_remote_foreground(
            '0:0.0 "ssh devbox"',
            window_process="Ghostty",
            local_hostnames=("localpc",),
        )
        self.assertTrue(rf_nonhook_ssh.is_remote)
        self.assertEqual(rf_nonhook_ssh.host_candidate, "devbox")
        self.assertEqual(rf_nonhook_ssh.reason, "title_ssh")

        for ide_win in (
            _Win(process="Code", title="ssh://devbox/srv/app — Visual Studio Code"),
            _Win(process="Cursor", title="app.py — demo [SSH: devbox] — Cursor"),
            _Win(process="Code", title="app.py — demo — Visual Studio Code", document="ssh://devbox/srv/app"),
        ):
            self.assertTrue(is_remote_ide_window(ide_win), msg=ide_win.title)
            rf_ide = detect_remote_foreground(
                ide_win.title,
                window_process=ide_win.process,
                document=ide_win.document,
                local_hostnames=("localpc",),
            )
            self.assertTrue(rf_ide.is_remote, msg=ide_win.title)
            self.assertTrue(rf_ide.ide_remote_only, msg=ide_win.title)
            self.assertEqual(rf_ide.reason, "remote_ide", msg=ide_win.title)

        if os.name != "nt":
            # 4. Remote tmux pane isolation: slash/tilde session title must NOT inject bogus cwd_hint to bypass pane check
            with tempfile.TemporaryDirectory() as td:
                home = Path(td) / "home"
                repo_a = Path(td) / "demo"
                repo_b = Path(td) / "other"
                repo_a.mkdir(parents=True)
                repo_b.mkdir(parents=True)
                proc_root = Path(td) / "proc"
                proc_root.mkdir(parents=True)

                sib_sid = "a1b2c3d4-1111-4222-8333-444444444444"
                cl_dir = home / ".claude" / "projects" / "other"
                cl_dir.mkdir(parents=True)
                sib_jsonl = cl_dir / f"{sib_sid}.jsonl"
                sib_jsonl.write_text(
                    json.dumps(
                        {
                            "sessionId": sib_sid,
                            "cwd": str(repo_b),
                            "type": "user",
                            "message": {"role": "user", "content": "sibling session"},
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )

                # Focused Pane %1: empty bash in repo_a carrying stale title with `/rename 失效` and `~/other`
                _write_fake_proc(proc_root, 100, comm="bash", ppid=1, psid=100, tty_nr=0, cmdline=["bash"], cwd=str(repo_a))
                # Sibling Pane %2: live claude in repo_b holding sib_sid
                _write_fake_proc(
                    proc_root,
                    200,
                    comm="claude",
                    ppid=1,
                    psid=200,
                    tty_nr=0,
                    cmdline=["claude"],
                    cwd=str(repo_b),
                    fds={"5": str(sib_jsonl)},
                )

                for stale_title in (
                    f"claude [#{sib_sid[:8]}] · demo · /rename 失效 [@devbox]",
                    f"claude [#{sib_sid[:8]}] · demo · ~/other [@devbox]",
                ):
                    rf_rem = detect_remote_foreground(stale_title, local_hostnames=("localpc",))
                    self.assertEqual(rf_rem.cwd_hint, "", msg=stale_title)
                    fake_pane = {
                        "pane_id": "%1",
                        "pane_pid": 100,
                        "cwd": str(repo_a),
                        "pane_title": rf_rem.effective_title,
                    }
                    with mock.patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=fake_pane):
                        hit, err = rp_mod._resolve_remote_session(
                            {"cwd_hint": rf_rem.cwd_hint, "title": rf_rem.effective_title},
                            home,
                            proc_root,
                            {"HOME": str(home)},
                        )
                    self.assertEqual(err, "", msg=stale_title)
                    self.assertIsNotNone(hit, msg=stale_title)
                    assert hit is not None
                    self.assertEqual(hit["cli"], "workspace", msg=stale_title)
                    self.assertEqual(hit["matched_by"], "remote_cwd_only", msg=stale_title)
                    self.assertEqual(hit["cwd"], os.path.realpath(str(repo_a)), msg=stale_title)
                    self.assertNotEqual(hit.get("session_id"), sib_sid, msg=stale_title)

    def test_remote_foreground_tail_strippers_equivalence_and_linear_time(self) -> None:
        import random
        import re
        from agent_voice_input.remote_foreground import _strip_term_dim_tail, _strip_trailing_tags

        old_dim_re = re.compile(r"(?:\s*[—–]\s*|\s+-\s+|\s+)\d+\s*[×x]\s*\d+\s*$")
        old_tag_re = re.compile(
            r"(?:\s*\[(?:#|§|@|(?:agy|gemini|claude|codex):)[^\]]*\])+\s*$",
            re.IGNORECASE,
        )

        # 1. _strip_term_dim_tail direct cases & deterministic differential fuzz
        dim_samples = [
            "",
            "   ",
            "user@node:~/repo",
            "user@node:~/repo — 120×40",
            "user@node:~/repo – 80 x 24   ",
            "user@node:~/repo - 80x24",
            "user@node:~/repo-80x24",
            "user@node:~/repo 80x24",
            "user@node:~/repo 80x24a",
            "80x24",
            " 80x24",
            "—80×24",
            " - 80x24",
            "user@node:~/repo — 80×24 — zsh",
        ]
        for s in dim_samples:
            self.assertEqual(_strip_term_dim_tail(s), old_dim_re.sub("", s), msg=repr(s))

        rng = random.Random(20260302)
        dim_parts = ["", " ", "  ", "\t", "—", "–", "-", "80", "24", "×", "x", "X", "repo", "a", "80x24"]
        for _ in range(2_000):
            s = "".join(rng.choices(dim_parts, k=rng.randint(1, 10)))
            self.assertEqual(_strip_term_dim_tail(s), old_dim_re.sub("", s), msg=repr(s))

        # 2. _strip_trailing_tags direct cases (including nested `[` inside tag content) & differential fuzz
        tag_samples = [
            "",
            "   ",
            "user@node:~/repo   ",
            "user@node:~/repo [#12345678] [@box]",
            "user@node:~/repo [§abcdef12] [CLAUDE:12345678]   ",
            "user@node:~/repo [agy:1234] [gemini:5678] [codex:90ab]",
            "user@node:~/repo [#fix[1]",
            "user@node:~/repo [#fix[#2]",
            "user@node:~/repo [foo [#2]",
            "user@node:~/repo [foo] [#2]",
            "user@node:~/repo [#a] [bad [#b]",
            "user@node:~/repo [plain]",
            "[#only]",
            "  [#only]  ",
        ]
        for s in tag_samples:
            self.assertEqual(_strip_trailing_tags(s), old_tag_re.sub("", s), msg=repr(s))

        self.assertEqual(_strip_trailing_tags("user@node:~/repo [#fix[1]"), "user@node:~/repo")
        self.assertEqual(_strip_trailing_tags("user@node:~/repo [#fix[#2]"), "user@node:~/repo")
        self.assertEqual(_strip_trailing_tags("user@node:~/repo [foo [#2]"), "user@node:~/repo [foo")
        self.assertEqual(_strip_trailing_tags("user@node:~/repo   "), "user@node:~/repo   ")

        tag_parts = [
            "",
            " ",
            "\t",
            "[",
            "]",
            "#",
            "§",
            "@",
            "agy:",
            "AGY:",
            "gemini:",
            "claude:",
            "codex:",
            "foo",
            "[#1]",
            "[@box]",
            "[#fix[1]",
            "[#fix[#2]",
            "[plain]",
        ]
        for _ in range(2_000):
            s = "".join(rng.choices(tag_parts, k=rng.randint(1, 10)))
            self.assertEqual(_strip_trailing_tags(s), old_tag_re.sub("", s), msg=repr(s))

        # 3. Linear-time O(N) guards (wide 1.5s CI headroom, still >2.5x below quadratic regressions):
        # (a) Long prefix + 50,000 trailing tags catches O(N^2) per-iteration string slicing
        #     (O(N) index scan ~40ms under branch coverage; single-copy `text = text[:end]` takes >4.3s
        #     and double-copy `s = s[:lb].rstrip()` takes >10s even without coverage).
        prefix = "a" * 5_000_000
        many_tags = prefix + (" [#12345678]" * 50_000)
        t0 = time.perf_counter()
        stripped = _strip_trailing_tags(many_tags)
        elapsed_slice_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(
            stripped == prefix,
            msg=f"unexpected stripped result length: {len(stripped)} != {len(prefix)}",
        )
        self.assertLess(
            elapsed_slice_ms,
            1500.0,
            msg=f"O(N^2) slicing regression in _strip_trailing_tags: {elapsed_slice_ms:.2f}ms",
        )

        # (b) 8,000 tags followed by a non-matching tail catches O(N^2) regex backtracking
        #     (O(N) exits in <1ms; old trailing-tag regex takes >3.5s).
        backtrack_input = "user@node:~/repo" + (" [#12345678]" * 8_000) + " tail"
        t1 = time.perf_counter()
        untouched = _strip_trailing_tags(backtrack_input)
        elapsed_bt_ms = (time.perf_counter() - t1) * 1000.0
        self.assertEqual(untouched, backtrack_input)
        self.assertLess(
            elapsed_bt_ms,
            1500.0,
            msg=f"O(N^2) backtracking regression in _strip_trailing_tags: {elapsed_bt_ms:.2f}ms",
        )

    def test_retrospective_t1_1_linear_regex_guards_and_equivalence(self) -> None:
        """T1-1 / P1-3 / P1-4 / P2-2 / P2-5: verify eliminated O(N^2) hotspots preserve exact valid-input behavior and stay O(N)."""
        import re
        from agent_voice_input import (
            _remote_probe,
            http_transport,
            inline_hotwords,
            remote_foreground,
            session_ctx,
            workspace_agy,
        )

        # Equivalence checks on legitimate & edge inputs (including P1-4 leading punctuation & empty username)
        old_scheme_re = re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@]*:)[^/\s@]+(@)", re.IGNORECASE)
        for sample in (
            "proxy http://alice:s3cr3t@127.0.0.1:8080 failed",
            "plain error without url",
            "-https://:dummy@host.invalid",
            ".socks5://:pw:extra@proxy.local:1080/path",
            "123http://u:p@h and foo+bar://:tok@x",
            "://no-scheme:pw@host ---://:pw@host",
            "http://a:b@c://d:e@f",
            "http://user:pw@h1 http://user2:pw2@h2",
        ):
            self.assertEqual(
                http_transport._redact_scheme_userinfo_secrets(sample),
                old_scheme_re.sub(r"\1[REDACTED]\2", sample),
                msg=repr(sample),
            )
        self.assertEqual(
            http_transport._redact_proxy_error_text("-https://:dummy@host.invalid"),
            "-https://:[REDACTED]@host.invalid",
        )
        self.assertIsNotNone(session_ctx._GENERIC_LOCAL_TERM_TITLE_RE.match("bash — 80×24"))
        self.assertIsNotNone(session_ctx._GENERIC_LOCAL_TERM_TITLE_RE.match("zsh - 120x40"))
        # Bracketed tmux index prefixes ([0:1]) must NOT match generic local terminal titles
        # so unscoped WSL2 tmux tabs cannot be hijacked by newer background non-tmux sessions.
        self.assertIsNone(session_ctx._GENERIC_LOCAL_TERM_TITLE_RE.match("[0:1] bash 80x24"))
        self.assertIsNone(session_ctx._GENERIC_LOCAL_TERM_TITLE_RE.match("bash80x24"))
        self.assertEqual(inline_hotwords._EMPTY_CODE_FENCE_RE.sub("", "hi\n```python   \n  \n```  \nok"), "hi\nok")
        self.assertEqual(
            workspace_agy._AGY_WIN_LIST_SEP_RE.split(r"C:\a\b , C:\c\d ; \\srv\share"),
            [r"C:\a\b", r"C:\c\d", r"\\srv\share"],
        )
        self.assertTrue(workspace_agy._has_trailing_prose_after_win_path(r"C:\repo\app and more"))
        self.assertFalse(workspace_agy._has_trailing_prose_after_win_path(r"C:\repo\app"))
        self.assertEqual(
            remote_foreground.extract_local_prompt_cwd(r"PS C:\Users\me\repo >", (), allow_windows_shell=True),
            r"C:\Users\me\repo",
        )
        self.assertEqual(
            remote_foreground.extract_local_prompt_cwd("pwsh | ~ >", (), allow_windows_shell=True),
            "~",
        )
        old_host_strip_re = re.compile(r"\s*\[@[^\]]*\]")
        for hsample in (
            "claude [#a1b2c3d4]   [@box1]   [@box2]",
            "[@box1] claude [#a1b2c3d4]",
            "foo [@unclosed [@b]",
            "foo   [@unclosed",
            "foo [@a][@b] bar",
        ):
            want = old_host_strip_re.sub("", hsample).strip()
            self.assertEqual(remote_foreground.strip_host_tags_from_title(hsample), want, msg=repr(hsample))
            self.assertEqual(_remote_probe._strip_host_tags_linear(hsample), want, msg=repr(hsample))
        self.assertEqual(
            _remote_probe._parse_title_hint("claude [#a1b2c3d4]   [@box1]")[0],
            "a1b2c3d4",
        )

        # Linear-time guards sized so quadratic baselines take >2s while linear code stays <50ms
        # (generous 1.5s CI headroom per docs/verification.md rule 5)
        unclosed_72k = "[@" * 72_000
        many_distinct_tags = " ".join(f"[@h{i}]" for i in range(32_000))
        hotspots = [
            ("http_transport_no_scheme", lambda: http_transport._redact_proxy_error_text("a" * 32_000 + "X")),
            ("http_transport_64k_with_sep_and_at", lambda: http_transport._redact_proxy_error_text("a" * 65_536 + "://x@")),
            ("http_transport_many_seps", lambda: http_transport._redact_proxy_error_text("://" * 20_000 + "@")),
            ("session_ctx_generic_term", lambda: session_ctx._GENERIC_LOCAL_TERM_TITLE_RE.match("bash" + " " * 25_000 + "X")),
            ("inline_hotwords_empty_fence", lambda: inline_hotwords._EMPTY_CODE_FENCE_RE.sub("", "```" + " " * 20_000 + "X")),
            ("workspace_agy_prose_word", lambda: workspace_agy._AGY_WIN_TRAILING_PROSE_WORD_RE.search(" " * 20_000 + "X")),
            ("workspace_agy_list_sep", lambda: workspace_agy._AGY_WIN_LIST_SEP_RE.split(" " * 25_000 + "X")),
            (
                "workspace_agy_line_path_32k",
                lambda: workspace_agy._extract_paths_from_metadata_block(
                    "C:\\a" + " " * 32_000 + " <x>", Path("/tmp"), wsl=False
                ),
            ),
            ("remote_fg_win_drive", lambda: remote_foreground.extract_local_prompt_cwd("PS C:\\" + " " * 25_000 + "X", (), allow_windows_shell=True)),
            ("remote_fg_win_prefixed", lambda: remote_foreground.extract_local_prompt_cwd("pwsh | C:\\" + " " * 25_000 + "X", (), allow_windows_shell=True)),
            ("remote_fg_host_tag_spaces", lambda: remote_foreground.strip_host_tags_from_title(" " * 32_000 + "[@unclosed")),
            ("remote_fg_host_tag_72k_unclosed", lambda: remote_foreground.strip_host_tags_from_title(unclosed_72k)),
            ("remote_fg_detect_72k_unclosed", lambda: remote_foreground.detect_remote_foreground(unclosed_72k, local_hostnames=("localpc",))),
            ("remote_fg_parse_32k_distinct_tags", lambda: remote_foreground.parse_window_host_tag(many_distinct_tags)),
            ("remote_probe_72k_unclosed", lambda: _remote_probe._parse_title_hint(unclosed_72k)),
        ]
        for label, fn in hotspots:
            t0 = time.perf_counter()
            fn()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 1500.0, msg=f"O(N^2) regression in {label}: {elapsed_ms:.2f}ms")

    def test_retrospective_t1_3_managed_hook_markers_and_bracket_tmux_prefix_parity(self) -> None:
        """T1-3 / P2-3: managed hook markers ([claude:#id], [§id], long hex/UUID) & [0:1] prefix parity."""
        from agent_voice_input import app_scope, remote_foreground, session_ctx

        # 1. _MANAGED_HOOK_MARKER_RE supports optional '#' after cli:, section sign '§', and full 32-hex / 36-char UUIDs
        hex32 = "0123456789abcdef0123456789abcdef"
        uuid36 = "0196c8e2-1234-7abc-9def-0123456789ab"
        self.assertEqual(
            app_scope.strip_managed_hook_session_title("codex [codex:#a1b2c3d4] · repo · ssh prod"),
            "codex [codex:#a1b2c3d4] · repo",
        )
        self.assertEqual(
            app_scope.strip_managed_hook_session_title("claude [claude:#a1b2c3d4] · repo · [SSH: fake]"),
            "claude [claude:#a1b2c3d4] · repo",
        )
        self.assertEqual(
            app_scope.strip_managed_hook_session_title("claude [§a1b2c3d4] · repo · [SSH: fake] [@devbox]"),
            "claude [§a1b2c3d4] · repo [@devbox]",
        )
        for local_title in (
            "claude [§a1b2c3d4] · repo · [SSH: fake]",
            "claude [claude:#a1b2c3d4] · repo · [SSH: fake]",
            "agy [agy:#a1b2c3d4] · repo · [SSH: fake]",
            f"claude [§{hex32}] · repo · ssh://fake/host",
            f"claude [claude:#{hex32}] · repo · [SSH: fake]",
            f"codex [codex:{uuid36}] · repo · [SSH: fake]",
        ):
            rf = remote_foreground.detect_remote_foreground(local_title, local_hostnames=("localpc",))
            self.assertFalse(rf.is_remote, msg=f"false remote_ide veto on {local_title!r}: {rf}")

        # 6-hex cli-prefixed tag is NOT valid in real parser (requires 8..36 hex), so must NOT be stripped as managed hook
        short_cli_title = "claude [claude:a1b2c3] · repo · [SSH: fake]"
        self.assertEqual(app_scope.strip_managed_hook_session_title(short_cli_title), short_cli_title)

        # 2. [0:1] / [0:1.2*] bracket tmux indices stripped before remote / Windows-shell detection
        for prefix in ("[0:1] ", "[0:1.2] ", "[0:1.2*] "):
            rf_rem = remote_foreground.detect_remote_foreground(
                f"{prefix}user@remotebox: ~/repo",
                local_hostnames=("localpc",),
            )
            self.assertTrue(rf_rem.is_remote, msg=prefix)
            self.assertEqual(rf_rem.host_candidate, "remotebox", msg=prefix)
            self.assertTrue(
                remote_foreground.is_explicit_windows_shell_title(f"{prefix}PS C:\\Users\\me\\repo"),
                msg=prefix,
            )
            self.assertIsNone(session_ctx._GENERIC_LOCAL_TERM_TITLE_RE.match(f"{prefix}bash"), msg=prefix)

        # 3. session_ctx._WIN_EXPLICIT_NON_WSL_TITLE_RE UNC parity
        self.assertIsNotNone(session_ctx._WIN_EXPLICIT_NON_WSL_TITLE_RE.match(r"PS \\server\share"))
        self.assertIsNotNone(session_ctx._WIN_EXPLICIT_NON_WSL_TITLE_RE.match("PS //server/share"))

    @unittest.skipIf(os.name == "nt", "POSIX remote-title-hook.sh shell script")
    def test_retrospective_t2_2_remote_title_hook_host_tag_and_trailing_semicolon(self) -> None:
        """T2-2 / P1-5: remote-title-hook.sh aligns AGENT_VOICE_INPUT_HOST_TAG with session_title.py and escapes trailing ';'."""
        hook_sh = REPO_ROOT / "integrations" / "remote" / "remote-title-hook.sh"
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_bin = base / ".local" / "bin"
            fake_bin.mkdir(parents=True)
            tmux_log = base / "tmux_argv.json"
            fake_tmux = fake_bin / "tmux"
            fake_tmux.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                f"open({str(tmux_log)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            os.chmod(fake_tmux, 0o755)
            master_fd, slave_fd = pty.openpty()
            try:
                slave_name = os.ttyname(slave_fd)
                base_env = {
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(base),
                    "AVI_TEST_TTY_PATH": slave_name,
                    "TMUX_PANE": "%7",
                }
                payload = json.dumps({"session_id": "a1b2c3d4-1111-4222-8333-444455556666", "cwd": "/srv/repo;"})

                # Case 1: explicit dotted AGENT_VOICE_INPUT_HOST_TAG='dev.lab' preserved verbatim (never truncated to 'dev')
                proc1 = subprocess.run(
                    ["/bin/sh", str(hook_sh), "claude"],
                    input=payload.encode("utf-8"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={**base_env, "AGENT_VOICE_INPUT_HOST_TAG": "dev.lab", "HOSTNAME": "otherhost.lan"},
                    timeout=5.0,
                    check=False,
                )
                self.assertEqual(proc1.returncode, 0, proc1.stderr.decode("utf-8", errors="replace"))
                osc1 = _drain_pty_master(master_fd).decode("utf-8", errors="replace")
                self.assertIn("[@dev.lab]", osc1)

                # Case 2: invalid override '---dev' MUST NOT be coerced into '[@dev]'; falls back to short HOSTNAME
                proc2 = subprocess.run(
                    ["/bin/sh", str(hook_sh), "claude"],
                    input=payload.encode("utf-8"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={**base_env, "AGENT_VOICE_INPUT_HOST_TAG": "---dev", "HOSTNAME": "realbox.prod.local"},
                    timeout=5.0,
                    check=False,
                )
                self.assertEqual(proc2.returncode, 0, proc2.stderr.decode("utf-8", errors="replace"))
                osc2 = _drain_pty_master(master_fd).decode("utf-8", errors="replace")
                self.assertIn("[@realbox]", osc2)
                self.assertNotIn("[@dev]", osc2)
                self.assertNotIn("[@-", osc2)

                # Case 3: invalid override + invalid HOSTNAME -> empty host tag -> title ends with ';' -> escaped as '\;' for tmux
                proc3 = subprocess.run(
                    ["/bin/sh", str(hook_sh), "claude"],
                    input=payload.encode("utf-8"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={**base_env, "AGENT_VOICE_INPUT_HOST_TAG": "---", "HOSTNAME": "---"},
                    timeout=5.0,
                    check=False,
                )
                self.assertEqual(proc3.returncode, 0, proc3.stderr.decode("utf-8", errors="replace"))
                osc3 = _drain_pty_master(master_fd).decode("utf-8", errors="replace")
                self.assertIn("claude [#a1b2c3d4] · repo;", osc3)
                self.assertNotIn("[@", osc3)
                argv = json.loads(tmux_log.read_text(encoding="utf-8"))
                self.assertEqual(argv[:4], ["select-pane", "-t", "%7", "-T"])
                self.assertTrue(argv[4].endswith(r"\;"), f"expected trailing semicolon escape, got {argv[4]!r}")
            finally:
                os.close(master_fd)
                os.close(slave_fd)


if __name__ == "__main__":
    unittest.main()
