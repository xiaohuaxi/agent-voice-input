"""Cross-platform and native Windows unit tests for remote_ssh transport, decoding, and process-tree cleanup."""
from __future__ import annotations

import gzip
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_voice_input import _os_compat, _remote_probe, remote_ssh
from agent_voice_input.config import RemoteConfig, RemoteHostConfig
from agent_voice_input.remote_ssh import (
    RemoteSshManager,
    build_safe_ssh_argv,
    decode_probe_stdout,
    resolve_ssh_executable,
)


class TestRemoteSshWindowsAndBranchHardening(unittest.TestCase):
    """Native Windows compatibility, decoding boundaries, breaker cooldown, and process-tree termination."""

    def test_resolve_ssh_executable_windows_wsl_posix_and_invalid_inputs(self) -> None:
        # Reject unsafe/control-char/flag inputs
        for bad in ("-oProxyCommand=bad", "ssh\nfoo", "ssh\x7f", '"-bad/path"'):
            self.assertIsNone(resolve_ssh_executable(bad, env={"PATH": "/usr/bin"}))

        # Native Windows discovery: SystemRoot\System32\OpenSSH\ssh.exe & ProgramFiles fallback
        win_sys_ssh = os.path.join(r"C:\Windows", "System32", "OpenSSH", "ssh.exe")
        win_pf_ssh = os.path.join(r"C:\Program Files", "OpenSSH", "ssh.exe")
        win_pf86_ssh = os.path.join(r"C:\Program Files (x86)", "OpenSSH", "ssh.exe")
        win_env = {
            "SystemRoot": r"C:\Windows",
            "ProgramFiles": r"C:\Program Files",
            "ProgramFiles(x86)": r"C:\Program Files (x86)",
            "Path": "",
        }
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat, "current_posix_uid", return_value=None),
            mock.patch.object(remote_ssh, "is_hermetic_env", return_value=False),
            mock.patch.object(remote_ssh.shutil, "which", return_value=None),
        ):
            with mock.patch.object(
                remote_ssh.os.path, "isfile", side_effect=lambda p: str(p) == win_sys_ssh
            ):
                self.assertEqual(resolve_ssh_executable("ssh", env=win_env), win_sys_ssh)
                self.assertEqual(resolve_ssh_executable("ssh.exe", env=win_env), win_sys_ssh)
            with mock.patch.object(
                remote_ssh.os.path, "isfile", side_effect=lambda p: str(p) == win_pf_ssh
            ):
                self.assertEqual(resolve_ssh_executable("ssh", env=win_env), win_pf_ssh)
            with mock.patch.object(
                remote_ssh.os.path, "isfile", side_effect=lambda p: str(p) == win_pf86_ssh
            ):
                self.assertEqual(resolve_ssh_executable("ssh.exe", env=win_env), win_pf86_ssh)
            # Non-ssh custom binary name on Windows does not fall through to OpenSSH candidates
            with mock.patch.object(remote_ssh.os.path, "isfile", return_value=True):
                self.assertIsNone(resolve_ssh_executable("my-custom-ssh", env=win_env))
            # Explicit Windows drive path not found on disk does NOT try WSL /mnt/<drive> on native Windows
            with mock.patch.object(Path, "is_file", return_value=False):
                self.assertIsNone(resolve_ssh_executable(r"C:\Missing\ssh.exe", env=win_env))

        # Native Windows hermetic env refuses host OpenSSH fallback
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat, "current_posix_uid", return_value=None),
            mock.patch.object(remote_ssh, "is_hermetic_env", return_value=True),
            mock.patch.object(remote_ssh.shutil, "which", return_value=None),
            mock.patch.object(remote_ssh.os.path, "isfile", return_value=True),
        ):
            self.assertIsNone(resolve_ssh_executable("ssh.exe", env={"PATH": ""}))
            self.assertIsNone(resolve_ssh_executable("ssh", env={"PATH": ""}))

        # POSIX non-hermetic fallback to standard directories & shutil.which without explicit PATH
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=False),
            mock.patch.object(_os_compat, "current_posix_uid", return_value=1000),
            mock.patch.object(remote_ssh, "is_hermetic_env", return_value=False),
            mock.patch.object(remote_ssh.shutil, "which", return_value=None),
            mock.patch.object(
                remote_ssh.os.path, "isfile", side_effect=lambda p: str(p) == "/usr/bin/ssh"
            ),
            mock.patch.object(remote_ssh.os, "access", return_value=True),
        ):
            self.assertEqual(resolve_ssh_executable("ssh", env={}), "/usr/bin/ssh")
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=False),
            mock.patch.object(_os_compat, "current_posix_uid", return_value=1000),
            mock.patch.object(remote_ssh, "is_hermetic_env", return_value=False),
            mock.patch.object(remote_ssh.shutil, "which", return_value="/usr/local/bin/ssh.exe"),
        ):
            self.assertEqual(resolve_ssh_executable("ssh.exe", env={}), "/usr/local/bin/ssh.exe")
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=False),
            mock.patch.object(_os_compat, "current_posix_uid", return_value=1000),
            mock.patch.object(remote_ssh, "is_hermetic_env", return_value=True),
            mock.patch.object(remote_ssh.shutil, "which", return_value=None),
        ):
            self.assertIsNone(resolve_ssh_executable("ssh.exe", env={"PATH": ""}))

    def test_control_socket_pattern_and_build_safe_ssh_argv_windows_and_errors(self) -> None:
        hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")

        # Windows: current_posix_uid() is None -> returns "" without calling os.getuid()
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat, "current_posix_uid", return_value=None),
        ):
            rt_dir = Path(td) / "rt"
            self.assertEqual(remote_ssh._resolve_control_socket_pattern(rt_dir), "")
            argv_win = build_safe_ssh_argv("ssh", hcfg, runtime_dir=rt_dir, enable_multiplexing=True)
            self.assertNotIn("ControlMaster=auto", argv_win)
            self.assertEqual(argv_win[-4:], ["--", "devbox", "python3", "-"])

        # POSIX: runtime_dir ensure_secure_dir fails -> falls back to /tmp/avi-ssh-<uid>; both fail -> ""
        with (
            mock.patch.object(_os_compat, "is_windows", return_value=False),
            mock.patch.object(_os_compat, "current_posix_uid", return_value=1234),
            mock.patch.object(remote_ssh, "ensure_secure_dir", side_effect=OSError("perm")),
        ):
            short_fake = Path("avi-short-rt")
            self.assertEqual(remote_ssh._resolve_control_socket_pattern(short_fake), "")
            argv_nomux = build_safe_ssh_argv(
                "/usr/bin/ssh", hcfg, runtime_dir=short_fake, enable_multiplexing=True
            )
            self.assertNotIn("ControlMaster=auto", argv_nomux)

        # Reject unsafe ssh_target and unsafe ssh_bin
        bad_host = mock.Mock(name="bad", ssh_target="-oProxyCommand=x")
        with self.assertRaises(ValueError):
            build_safe_ssh_argv("/usr/bin/ssh", bad_host)
        with self.assertRaises(ValueError):
            build_safe_ssh_argv("-bad", hcfg)

    def test_decode_probe_stdout_and_schema_validation_boundaries(self) -> None:
        magic = _remote_probe.PROBE_FRAME_MAGIC
        with self.assertRaisesRegex(ValueError, "empty"):
            decode_probe_stdout(b"")
        with self.assertRaisesRegex(ValueError, "truncated probe frame header"):
            decode_probe_stdout(magic + b"\x00\x01")
        with self.assertRaisesRegex(ValueError, "invalid compressed probe length"):
            decode_probe_stdout(magic + struct.pack(">I", 0))
        with self.assertRaisesRegex(ValueError, "truncated compressed probe payload"):
            decode_probe_stdout(magic + struct.pack(">I", 10) + b"123")
        with self.assertRaisesRegex(ValueError, "too large"):
            decode_probe_stdout(b"\x1f\x8b" + b"x" * (remote_ssh.MAX_COMPRESSED_STDOUT_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "missing probe magic"):
            decode_probe_stdout(b"not-a-probe-frame")

        # Raw gzip stream exceeding decompression cap and truncated gzip stream
        big_gz = gzip.compress(b"A" * 4096)
        with self.assertRaisesRegex(ValueError, "decompression cap"):
            decode_probe_stdout(big_gz, max_decompressed_bytes=128)
        with self.assertRaisesRegex(ValueError, "truncated gzip"):
            decode_probe_stdout(big_gz[:-6])

        # Non-dict JSON payload
        with self.assertRaisesRegex(ValueError, "JSON object"):
            decode_probe_stdout(_remote_probe.pack_probe_stdout(["not", "a", "dict"]))  # type: ignore[arg-type]

        # Pong payload
        pong = decode_probe_stdout(
            _remote_probe.pack_probe_stdout({"ok": True, "pong": True, "python": "3.12.1", "hostname": "devbox"})
        )
        self.assertTrue(pong["pong"])
        self.assertEqual(pong["python"], "3.12.1")

        base_ok = {"ok": True, "cli": "claude", "session_id": "abc12345"}
        for bad_payload, err_re in (
            ({**base_ok, "cli": "evil"}, "unexpected remote cli"),
            ({**base_ok, "session_id": ""}, "invalid remote session_id"),
            ({**base_ok, "session_id": "../escape"}, "invalid remote session_id"),
            ({**base_ok, "turns": "not-a-list"}, "invalid remote turns"),
            ({**base_ok, "turns": [["system", "bad"]]}, "invalid remote turn entry"),
            ({**base_ok, "prior_turns": "not-a-list"}, "invalid remote prior_turns"),
            ({**base_ok, "prior_turns": [["user", 123]]}, "invalid remote prior_turn entry"),
            (
                {**base_ok, "prior_turns": [["user", "x" * (_remote_probe.COLD_START_PRIOR_MAX_CHARS + 6000)]]},
                "exceeds size limit",
            ),
        ):
            with self.subTest(err_re=err_re):
                with self.assertRaisesRegex(ValueError, err_re):
                    decode_probe_stdout(_remote_probe.pack_probe_stdout(bad_payload))

        # Control chars / unicode line sep filtering + repo_files / skill_names dedup & cap
        rich = decode_probe_stdout(
            _remote_probe.pack_probe_stdout(
                {
                    **base_ok,
                    "git_hotwords": ["valid", "bad\x01ctrl", "bad\u2028sep", "bad\u0085nel", "   ", 123],
                    "shallow_files": "not-a-list",
                    "repo_files": [123, "src/a.py", "SRC/A.PY", *(f"src/f{i}.py" for i in range(30))],
                    "skill_names": [123, "my-skill", "MY-SKILL", *(f"sk-{i}" for i in range(25))],
                }
            )
        )
        self.assertEqual(rich["git_hotwords"], ["valid"])
        self.assertEqual(rich["shallow_files"], [])
        self.assertEqual(len(rich["repo_files"]), _remote_probe.S1_MAX_FILES)
        self.assertEqual(rich["repo_files"][0], "src/a.py")
        self.assertEqual(len(rich["skill_names"]), _remote_probe.S1_MAX_SKILLS)
        self.assertEqual(rich["skill_names"][0], "my-skill")

    def test_terminate_and_reap_proc_windows_tree_and_pipe_helpers(self) -> None:
        class _BadPipe:
            def __init__(self) -> None:
                self.close_calls = 0

            def write(self, _d: bytes) -> int:
                raise BrokenPipeError("broken")

            def flush(self) -> None:
                pass

            def fileno(self) -> int:
                raise OSError("closed")

            def close(self) -> None:
                self.close_calls += 1
                raise OSError("close failed")

        p_in = _BadPipe()
        remote_ssh._write_pipe_and_close(p_in, b"data")
        self.assertEqual(p_in.close_calls, 1)

        p_rd = _BadPipe()
        sink = bytearray()
        remote_ssh._read_pipe_bounded(p_rd, sink, 10)
        self.assertEqual(sink, bytearray())
        self.assertEqual(p_rd.close_calls, 1)

        # Windows ChildProcessTree termination uses Job Object terminate/close and NEVER closes stdio pipes
        fake_job = mock.Mock()
        fake_job.closed = False
        fake_job.terminate.return_value = True
        fake_proc = mock.Mock()
        fake_proc.pid = 4242
        fake_proc.poll.return_value = None
        fake_proc.wait.side_effect = [subprocess.TimeoutExpired("ssh", 1.0), 0]
        fake_proc.stdin = _BadPipe()
        fake_proc.stdout = _BadPipe()
        fake_proc.stderr = _BadPipe()
        tree = _os_compat.ChildProcessTree(fake_proc, job=fake_job)

        with mock.patch.object(_os_compat, "is_windows", return_value=True):
            remote_ssh._terminate_and_reap_proc(tree)
        self.assertGreaterEqual(fake_job.terminate.call_count, 1)
        fake_job.close.assert_called_once()
        fake_proc.kill.assert_called_once()
        self.assertEqual(fake_proc.stdin.close_calls, 0)
        self.assertEqual(fake_proc.stdout.close_calls, 0)
        self.assertEqual(fake_proc.stderr.close_calls, 0)

        # Bare Popen fallback on Windows also works without AttributeError
        bare_proc = mock.Mock()
        bare_proc.pid = 4243
        bare_proc.poll.return_value = None
        bare_proc.wait.return_value = 0
        bare_proc.stdin = bare_proc.stdout = bare_proc.stderr = None
        with mock.patch.object(_os_compat, "is_windows", return_value=True):
            remote_ssh._terminate_and_reap_proc(bare_proc)
        bare_proc.kill.assert_called_once()

    def test_terminate_and_reap_proc_does_not_close_active_reader_pipe_or_race_fd_reuse(self) -> None:
        """P1-1 regression: external termination must never close an active reader fd (prevents fd reuse cross-read)."""
        r_a, w_a = os.pipe()
        r_a_file = os.fdopen(r_a, "rb", buffering=0)
        r_b = -1
        w_b = -1
        sink = bytearray()
        first_chunk_read = threading.Event()
        allow_second_read = threading.Event()
        real_os_read = os.read
        target_fd = r_a_file.fileno()
        read_calls = 0

        def _controlled_read(fd: int, n: int) -> bytes:
            nonlocal read_calls
            if fd == target_fd:
                read_calls += 1
                if read_calls == 1:
                    data = real_os_read(fd, n)
                    first_chunk_read.set()
                    allow_second_read.wait(timeout=3.0)
                    return data
            return real_os_read(fd, n)

        th: threading.Thread | None = None
        try:
            os.write(w_a, b"probe_A")
            with mock.patch.object(remote_ssh.os, "read", side_effect=_controlled_read):
                th = threading.Thread(
                    target=remote_ssh._read_pipe_bounded,
                    args=(r_a_file, sink, 1024),
                    daemon=True,
                )
                th.start()
                self.assertTrue(first_chunk_read.wait(timeout=2.0))

                # Simulate external timeout/cancel/close calling _terminate_and_reap_proc while reader is active
                fake_job = mock.Mock()
                fake_job.closed = False
                fake_proc = mock.Mock()
                fake_proc.poll.return_value = None
                fake_proc.wait.return_value = 0
                fake_proc.stdin = None
                fake_proc.stdout = r_a_file
                fake_proc.stderr = None
                tree = _os_compat.ChildProcessTree(fake_proc, job=fake_job)
                with mock.patch.object(_os_compat, "is_windows", return_value=True):
                    remote_ssh._terminate_and_reap_proc(tree)

                # Reader pipe MUST remain open until reader thread exits; a newly opened pipe gets a fresh fd
                self.assertFalse(r_a_file.closed)
                r_b, w_b = os.pipe()
                self.assertNotEqual(r_b, target_fd)
                os.write(w_b, b"probe_B")
                os.close(w_b)
                w_b = -1

                # Child exits -> write end closes -> reader observes natural EOF and closes r_a_file itself
                os.close(w_a)
                w_a = -1
                allow_second_read.set()
                th.join(timeout=2.0)
                self.assertFalse(th.is_alive())

            self.assertTrue(r_a_file.closed)
            self.assertEqual(bytes(sink), b"probe_A")
            self.assertEqual(real_os_read(r_b, 64), b"probe_B")
        finally:
            allow_second_read.set()
            if w_a >= 0:
                os.close(w_a)
            if w_b >= 0:
                os.close(w_b)
            if th is not None and th.is_alive():
                th.join(timeout=2.0)
            if not r_a_file.closed:
                r_a_file.close()
            if r_b >= 0:
                os.close(r_b)

    def test_run_ssh_probe_once_closes_unstarted_pipes_when_thread_start_fails(self) -> None:
        """Early exception before all I/O threads start must still close unstarted pipes with 0 ResourceWarning."""
        hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
        rem_cfg = RemoteConfig(timeout_ms=400, hosts=(hcfg,))
        with tempfile.TemporaryDirectory() as td:
            mgr = RemoteSshManager(
                rem_cfg,
                env={"PATH": "/usr/bin"},
                runtime_dir=Path(td),
                hard_timeout_sec=1.0,
                enable_multiplexing=False,
            )
            try:
                real_start = threading.Thread.start
                start_count = 0

                def _fail_second_start(self_th: threading.Thread) -> None:
                    nonlocal start_count
                    start_count += 1
                    if start_count == 2:
                        raise RuntimeError("cannot start reader thread")
                    real_start(self_th)

                with (
                    mock.patch.object(remote_ssh, "resolve_ssh_executable", return_value=sys.executable),
                    mock.patch.object(
                        remote_ssh,
                        "build_safe_ssh_argv",
                        return_value=[sys.executable, "-c", "import time; time.sleep(5)"],
                    ),
                    mock.patch.object(threading.Thread, "start", _fail_second_start),
                ):
                    with self.assertRaisesRegex(RuntimeError, "cannot start reader thread"):
                        mgr._run_ssh_probe_once(hcfg, {"v": 1}, timeout_sec=1.0)
            finally:
                mgr.close()

    def test_remote_ssh_manager_probe_timeout_abort_breaker_ping_and_close(self) -> None:
        now_box = [100.0]
        hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
        rem_cfg = RemoteConfig(timeout_ms=400, hosts=(hcfg,))
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td)
            mgr = RemoteSshManager(
                rem_cfg,
                env={"PATH": "/usr/bin"},
                runtime_dir=rt_dir,
                clock_fn=lambda: now_box[0],
                hard_timeout_sec=0.2,
                enable_multiplexing=False,
            )
            try:
                mgr.update_config(rem_cfg, runtime_dir=rt_dir)

                # 1. Missing ssh binary -> clean error
                with mock.patch.object(remote_ssh, "resolve_ssh_executable", return_value=None):
                    resp, err, is_auth, aborted = mgr._run_ssh_probe_once(hcfg, {"v": 1})
                self.assertIsNone(resp)
                self.assertIn("ssh binary not found", err)
                self.assertFalse(is_auth)
                self.assertFalse(aborted)

                # 2. Pre-aborted event short-circuits before spawn (never touches host /tmp)
                pre_abort = threading.Event()
                pre_abort.set()
                with (
                    mock.patch.object(remote_ssh, "resolve_ssh_executable", return_value=sys.executable),
                    mock.patch.object(
                        remote_ssh,
                        "ensure_secure_dir",
                        side_effect=AssertionError("must not touch host /tmp when multiplexing disabled"),
                    ),
                ):
                    resp2, err2, _, aborted2 = mgr._run_ssh_probe_once(
                        hcfg, {"v": 1}, abort_evt=pre_abort
                    )
                self.assertIsNone(resp2)
                self.assertEqual(err2, "aborted")
                self.assertTrue(aborted2)

                # 3. Spawn OSError handled cleanly
                with (
                    mock.patch.object(remote_ssh, "resolve_ssh_executable", return_value=sys.executable),
                    mock.patch.object(remote_ssh.subprocess, "Popen", side_effect=OSError("enoent")),
                ):
                    resp3, err3, _, aborted3 = mgr._run_ssh_probe_once(hcfg, {"v": 1})
                self.assertIsNone(resp3)
                self.assertIn("failed to spawn ssh", err3)
                self.assertFalse(aborted3)

                # 4. Real subprocess timeout kills child via ChildProcessTree
                with (
                    mock.patch.object(remote_ssh, "resolve_ssh_executable", return_value=sys.executable),
                    mock.patch.object(
                        remote_ssh,
                        "build_safe_ssh_argv",
                        return_value=[sys.executable, "-c", "import time; time.sleep(10)"],
                    ),
                ):
                    resp_to, err_to, is_auth_to, aborted_to = mgr._run_ssh_probe_once(
                        hcfg, {"v": 1}, timeout_sec=0.15
                    )
                self.assertIsNone(resp_to)
                self.assertIn("timed out", err_to)
                self.assertFalse(is_auth_to)
                self.assertFalse(aborted_to)

                # 5. Real subprocess abort kills child promptly
                abort_mid = threading.Event()

                def _set_abort() -> None:
                    time.sleep(0.04)
                    abort_mid.set()

                th_ab = threading.Thread(target=_set_abort, daemon=True)
                th_ab.start()
                with (
                    mock.patch.object(remote_ssh, "resolve_ssh_executable", return_value=sys.executable),
                    mock.patch.object(
                        remote_ssh,
                        "build_safe_ssh_argv",
                        return_value=[sys.executable, "-c", "import time; time.sleep(10)"],
                    ),
                ):
                    resp_ab, err_ab, _, aborted_ab = mgr._run_ssh_probe_once(
                        hcfg, {"v": 1}, abort_evt=abort_mid, timeout_sec=5.0
                    )
                th_ab.join(timeout=2.0)
                self.assertIsNone(resp_ab)
                self.assertEqual(err_ab, "aborted")
                self.assertTrue(aborted_ab)

                # 6. Non-zero exit with auth error vs invalid payload decode
                with (
                    mock.patch.object(remote_ssh, "resolve_ssh_executable", return_value=sys.executable),
                    mock.patch.object(
                        remote_ssh,
                        "build_safe_ssh_argv",
                        return_value=[
                            sys.executable,
                            "-c",
                            "import sys; sys.stderr.write('Permission denied (publickey)\\n'); sys.exit(255)",
                        ],
                    ),
                ):
                    resp_auth, err_auth, is_auth_flag, _ = mgr._run_ssh_probe_once(
                        hcfg, {"v": 1}, timeout_sec=2.0
                    )
                self.assertIsNone(resp_auth)
                self.assertTrue(is_auth_flag)
                self.assertIn("Permission denied", err_auth)

                with (
                    mock.patch.object(remote_ssh, "resolve_ssh_executable", return_value=sys.executable),
                    mock.patch.object(
                        remote_ssh,
                        "build_safe_ssh_argv",
                        return_value=[
                            sys.executable,
                            "-c",
                            "import sys; sys.stdout.buffer.write(b'garbage'); sys.stdout.buffer.flush()",
                        ],
                    ),
                ):
                    resp_bad, err_bad, _, _ = mgr._run_ssh_probe_once(
                        hcfg, {"v": 1}, timeout_sec=2.0
                    )
                self.assertIsNone(resp_bad)
                self.assertIn("invalid remote probe payload", err_bad)

                # 7. Breaker cooldown, half-open, snapshot, and probe_host_ping hints
                with mgr._lock:
                    mgr._record_failure_locked("devbox", "timeout 1", is_auth=False, latency_ms=100)
                    mgr._record_failure_locked("devbox", "timeout 2", is_auth=False, latency_ms=120)
                    self.assertEqual(mgr._can_attempt_locked("devbox", allow_half_open=True), (False, False))
                snap = mgr.breaker_snapshot()
                self.assertTrue(snap["devbox"]["open"])
                self.assertTrue(snap["devbox"]["tripped"])

                # Advance past cooldown -> half-open allowed once, second concurrent rejected
                now_box[0] += remote_ssh.BREAKER_CONN_COOLDOWN_SEC + 1.0
                with mgr._lock:
                    self.assertEqual(mgr._can_attempt_locked("devbox", allow_half_open=False), (False, False))
                    self.assertEqual(mgr._can_attempt_locked("devbox", allow_half_open=True), (True, True))
                    self.assertEqual(mgr._can_attempt_locked("devbox", allow_half_open=True), (False, False))
                    mgr._record_failure_locked("devbox", "Permission denied", is_auth=True, latency_ms=50)
                snap_auth = mgr.breaker_snapshot()
                self.assertGreaterEqual(snap_auth["devbox"]["cooldown_remaining_sec"], 299.0)

                # probe_host_ping OK / FAIL auth / FAIL WSL2 hint / FAIL native Windows (no WSL2 hint)
                with mock.patch.object(
                    mgr, "_run_ssh_probe_once", return_value=({"ok": True, "python": "3.12.3"}, "", False, False)
                ):
                    st_ok, _, msg_ok = mgr.probe_host_ping(hcfg)
                self.assertEqual(st_ok, "OK")
                self.assertIn("python=3.12.3", msg_ok)

                with mock.patch.object(
                    mgr, "_run_ssh_probe_once", return_value=(None, "Permission denied", True, False)
                ):
                    st_f1, _, msg_f1 = mgr.probe_host_ping(hcfg)
                self.assertEqual(st_f1, "FAIL")
                self.assertIn("without password prompt", msg_f1)

                with (
                    mock.patch.object(mgr, "_run_ssh_probe_once", return_value=(None, "connect timeout", False, False)),
                    mock.patch.object(_os_compat, "is_windows", return_value=False),
                    mock.patch.object(_os_compat, "current_posix_uid", return_value=1000),
                    mock.patch.object(remote_ssh.os.path, "isfile", return_value=True),
                ):
                    st_f2, _, msg_f2 = mgr.probe_host_ping(hcfg)
                self.assertEqual(st_f2, "FAIL")
                self.assertIn("WSL2 hint", msg_f2)

                with (
                    mock.patch.object(mgr, "_run_ssh_probe_once", return_value=(None, "connect timeout", False, False)),
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat, "current_posix_uid", return_value=None),
                    mock.patch.object(remote_ssh.os.path, "isfile", return_value=True),
                ):
                    st_f3, _, msg_f3 = mgr.probe_host_ping(hcfg)
                self.assertEqual(st_f3, "FAIL")
                self.assertNotIn("WSL2 hint", msg_f3)

                # 8. spawn_async_task swallows callback error; cancel_prefetch trims >256 cancelled seqs
                ran_evt = threading.Event()

                def _boom() -> None:
                    ran_evt.set()
                    raise RuntimeError("ignore me")

                self.assertTrue(mgr.spawn_async_task(_boom, seq_id=500))
                self.assertTrue(ran_evt.wait(timeout=2.0))
                for i in range(1, 265):
                    mgr.cancel_prefetch(seq_id=i)
                self.assertLessEqual(len(mgr._cancelled_seqs), 256)
                self.assertFalse(mgr.spawn_async_task(lambda: None, seq_id=264))
            finally:
                mgr.close()

            # Closed manager rejects new work cleanly
            self.assertFalse(mgr.spawn_async_task(lambda: None))
            self.assertIsNone(
                mgr.fetch_with_budget(hcfg, {"v": 1}, cache_key=("devbox", "k"), budget_ms=10)
            )


if __name__ == "__main__":
    unittest.main()
