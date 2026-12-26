from __future__ import annotations

import array
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from agent_voice_input import cli as cli_mod  # noqa: E402
from agent_voice_input import cli_run as cli_run_mod  # noqa: E402
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.audio_proc import (  # noqa: E402
    TARGET_SAMPLE_RATE,
    pack_pcm16_mono_wav,
    process_wav,
    save_failed_audio,
)
from agent_voice_input.config import AudioConfig, Config, ensure_secure_dir  # noqa: E402
from agent_voice_input.daemon import (  # noqa: E402
    DaemonAlreadyRunningError,
    VoiceInputDaemon,
    send_control_command,
)
from agent_voice_input.platform_wsl import (  # noqa: E402
    ForegroundWindow,
    PasteOutcome,
    SHIM_SCRIPT,
    list_win_shim_sources,
    read_win_shim_source,
    run_win_shim_self_check,
)
from agent_voice_input.refiner_core import NoopRefiner  # noqa: E402
from agent_voice_input.session_registry import (  # noqa: E402
    SESSION_REGISTRY_PRUNE_INTERVAL_SEC,
    SESSION_REGISTRY_TTL_SEC,
    prune_stale_session_registry,
    write_session_registry_entry,
)


def _dbfs_amp(dbfs: float) -> int:
    return max(1, min(32767, int(round((10.0 ** (dbfs / 20.0)) * 32767.0))))


def _build_test_wav(duration_sec: float, bursts: list[tuple[float, float, float]]) -> bytes:
    """Synthesize a 16 kHz mono WAV with sine bursts ``(start_sec, dur_sec, dbfs)``."""
    total = int(round(duration_sec * TARGET_SAMPLE_RATE))
    samples = array.array("h", [0]) * total
    for start_s, len_s, dbfs in bursts:
        amp = _dbfs_amp(dbfs)
        s_idx = max(0, min(total, int(round(start_s * TARGET_SAMPLE_RATE))))
        e_idx = max(s_idx, min(total, int(round((start_s + len_s) * TARGET_SAMPLE_RATE))))
        for i in range(s_idx, e_idx):
            val = int(round(amp * math.sin(2.0 * math.pi * 220.0 * (i - s_idx) / TARGET_SAMPLE_RATE)))
            # Ensure non-zero samples at sine zero-crossings do not skew exact voiced duration too low
            if val == 0:
                val = max(1, amp // 2)
            samples[i] = val
    return pack_pcm16_mono_wav(samples, sample_rate=TARGET_SAMPLE_RATE)


class _DummyAsr(BaseAsrProvider):
    provider_name = "dashscope"
    model = "qwen3-asr-flash"

    def __init__(self, text: str = "recovered text") -> None:
        self._text = text

    def transcribe(
        self, wav_bytes: bytes, *, context: object = None, cancel_token: object = None, **kwargs: object
    ) -> AsrResult:
        del wav_bytes, context, cancel_token, kwargs
        return AsrResult(text=self._text, provider=self.provider_name, model=self.model, latency_ms=12)


class _DummyPlatform:
    def __init__(self, outcome: PasteOutcome | None = None) -> None:
        self.outcome = outcome or PasteOutcome(True, True, "ok", "ghostty")
        self.closed = False
        self.deliver_calls: list[str] = []
        self.deliver_kwargs: list[dict[str, object]] = []

    def start_event_listener(self, cb: object, *, stop_evt: object = None) -> None:
        del cb

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow(hwnd=101, process="ghostty", title="agy")

    def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kwargs: object) -> PasteOutcome:
        del seq_id, target_hwnd
        self.deliver_calls.append(text)
        self.deliver_kwargs.append(dict(kwargs))
        if kwargs.get("clipboard_only"):
            return PasteOutcome(False, True, "clipboard_only", "ghostty", used_clipboard_paste=False)
        return self.outcome

    def hud(self, *args: object, **kwargs: object) -> None:
        del args, kwargs

    def beep(self, kind: str) -> None:
        del kind

    def close(self, *, deadline: float | None = None) -> None:
        self.closed = True


class RuntimeHygieneAndGateV0102Tests(unittest.TestCase):
    @unittest.skipIf(
        os.name == "nt",
        "POSIX-only: fcntl.flock, AF_UNIX control.sock, and unprivileged symlink daemon.lock checks",
    )
    def test_daemon_flock_single_instance_cloexec_no_unlink_and_cli_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            iso_home = ensure_secure_dir(Path(td) / "home")
            env = {
                "HOME": str(iso_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-unit-dummy-000000",
            }
            cfg = Config()

            d1 = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_DummyPlatform(),
                asr_provider=_DummyAsr(),
                refiner=NoopRefiner(),
            )
            t1 = threading.Thread(target=d1.serve_forever, daemon=True)
            t1.start()
            child: subprocess.Popen[bytes] | None = None
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if d1.sock_path.exists():
                        try:
                            st_resp = send_control_command(rt, {"cmd": "status"}, timeout_sec=10.0)
                            if st_resp.get("ok"):
                                break
                        except Exception:
                            pass
                    time.sleep(0.02)
                else:
                    self.fail("daemon 1 did not become ready in time")

                self.assertTrue(d1.lock_path.is_file())
                self.assertEqual(stat.S_IMODE(d1.lock_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(d1.pid_path.stat().st_mode), 0o600)
                self.assertIsNotNone(d1._lock_fd)
                assert d1._lock_fd is not None
                self.assertFalse(os.get_inheritable(d1._lock_fd.fileno()))

                # Spawn a long-lived child process while d1 holds daemon.lock to prove O_CLOEXEC prevents inheritance
                child = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

                # Second daemon in the same runtime_dir fails fast without clobbering d1's control.sock or daemon.pid
                d2 = VoiceInputDaemon(
                    cfg,
                    env=env,
                    runtime_dir=rt,
                    platform=_DummyPlatform(),
                    asr_provider=_DummyAsr(),
                    refiner=NoopRefiner(),
                )
                with self.assertRaises(DaemonAlreadyRunningError) as ctx_err:
                    d2.serve_forever()
                self.assertEqual(ctx_err.exception.pid, os.getpid())
                self.assertTrue(d1.sock_path.exists())
                self.assertTrue(d1.pid_path.exists())
                st_after = send_control_command(rt, {"cmd": "status"}, timeout_sec=10.0)
                self.assertTrue(st_after.get("ok"))

                # Unstarted offline instance close() also leaves active runtime files untouched
                d_unused = VoiceInputDaemon(
                    cfg,
                    env=env,
                    runtime_dir=rt,
                    platform=_DummyPlatform(),
                    asr_provider=_DummyAsr(),
                    refiner=NoopRefiner(),
                )
                d_unused.close()
                self.assertTrue(d1.sock_path.exists())
                self.assertTrue(d1.pid_path.exists())

                # CLI `daemon` subcommand prints friendly message with holder PID and returns exit code 1
                err_buf = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("agent_voice_input.daemon.create_platform", return_value=_DummyPlatform()),
                    redirect_stderr(err_buf),
                ):
                    rc_cli = cli_mod.main(["daemon", "--refiner", "off"])
                self.assertEqual(rc_cli, 1)
                self.assertIn(f"already running (pid={os.getpid()})", err_buf.getvalue())

                # Shut down d1 while `child` is STILL alive: lock must release cleanly and daemon.lock is NOT unlinked
                lock_ino_before = d1.lock_path.stat().st_ino
                send_control_command(rt, {"cmd": "shutdown"}, timeout_sec=10.0)
                t1.join(timeout=10.0)
                self.assertFalse(t1.is_alive())
                self.assertTrue(d1.lock_path.is_file())
                self.assertEqual(d1.lock_path.stat().st_ino, lock_ino_before)
                self.assertEqual(d1.lock_path.read_text(encoding="utf-8"), "")
                self.assertFalse(d1.sock_path.exists())
                self.assertFalse(d1.pid_path.exists())
                self.assertIsNone(child.poll(), "child process should still be running")

                # Instance 3 can immediately acquire the lock even while `child` is still alive
                d3 = VoiceInputDaemon(
                    cfg,
                    env=env,
                    runtime_dir=rt,
                    platform=_DummyPlatform(),
                    asr_provider=_DummyAsr(),
                    refiner=NoopRefiner(),
                )
                try:
                    d3.acquire_lock()
                    self.assertIsNotNone(d3._lock_fd)
                finally:
                    d3.close()
            finally:
                if child is not None and child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10.0)
                d1.close()
                if t1.is_alive():
                    t1.join(timeout=10.0)

            # Symlink guard on daemon.lock
            rt_sym = ensure_secure_dir(Path(td) / "rt_sym")
            victim = Path(td) / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            (rt_sym / "daemon.lock").symlink_to(victim)
            d_sym = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt_sym,
                platform=_DummyPlatform(),
                asr_provider=_DummyAsr(),
                refiner=NoopRefiner(),
            )
            try:
                with self.assertRaises(OSError):
                    d_sym.acquire_lock()
                self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
            finally:
                d_sym.close()

            # `_cmd_stop` NEVER sends SIGTERM to an old PID left in an unlocked `daemon.lock` OR a stale `daemon.pid`
            # whose PID has been recycled by a non-daemon same-user process (here: `os.getpid()` itself)!
            import fcntl

            rt_stale_lock = ensure_secure_dir(Path(td) / "rt_stale_lock")
            (rt_stale_lock / "daemon.lock").write_text("765432\n", encoding="utf-8")
            os.chmod(rt_stale_lock / "daemon.lock", 0o600)
            (rt_stale_lock / "daemon.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
            (rt_stale_lock / "control.sock").write_text("stale", encoding="utf-8")
            sigterm_targets: list[int] = []
            real_os_kill = os.kill

            def _spy_kill(pid_arg: int, sig_arg: int) -> None:
                if sig_arg != 0:
                    sigterm_targets.append(pid_arg)
                    return  # Never forward non-zero signals to test runner!
                real_os_kill(pid_arg, sig_arg)

            with (
                mock.patch.object(cli_run_mod.os, "kill", side_effect=_spy_kill),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli_run_mod._cmd_stop({**env, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_stale_lock)}), 0)
            self.assertEqual(sigterm_targets, [])
            self.assertFalse((rt_stale_lock / "daemon.pid").exists())
            self.assertFalse((rt_stale_lock / "control.sock").exists())

            # `_cmd_stop` & `restart` lock-coordination: if another live daemon holds daemon.lock,
            # `_cmd_stop` does not unlink its files and `restart` aborts cleanly instead of colliding.
            rt_race = ensure_secure_dir(Path(td) / "rt_race")
            env_race = {**env, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_race)}
            (rt_race / "daemon.pid").write_text("999998\n", encoding="utf-8")
            (rt_race / "control.sock").write_text("live-sock", encoding="utf-8")
            held_fd = os.open(str(rt_race / "daemon.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            os.fchmod(held_fd, 0o600)
            fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                err_race = io.StringIO()
                with (
                    mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=ConnectionRefusedError("starting")),
                    mock.patch.object(cli_run_mod.os, "kill", side_effect=ProcessLookupError(3, "gone")),
                    mock.patch.object(cli_run_mod.time, "sleep", lambda _s: None),
                    mock.patch.object(cli_run_mod.time, "monotonic", side_effect=[0.0, 10.0, 20.0, 30.0]),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(err_race),
                ):
                    self.assertEqual(cli_run_mod._cmd_stop(env_race), 1)
                self.assertTrue((rt_race / "control.sock").exists())
                self.assertTrue((rt_race / "daemon.pid").exists())

                err_rst = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {**env_race, "DISPLAY": ":99"}, clear=True),
                    mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                    mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                    mock.patch.object(cli_run_mod, "_macos_gui_preflight", return_value=cli_run_mod._MacosGuiPreflight(checked=False)),
                    mock.patch.object(cli_run_mod, "_cmd_stop", return_value=0),
                    mock.patch.object(cli_run_mod, "_wait_daemon_lock_free", return_value=False),
                    redirect_stderr(err_rst),
                ):
                    rc_rst = cli_mod.main(["restart"])
                self.assertEqual(rc_rst, 1)
                self.assertIn("still holds daemon.lock", err_rst.getvalue())
            finally:
                fcntl.flock(held_fd, fcntl.LOCK_UN)
                os.close(held_fd)

    def test_retry_suppresses_duplicate_stdout_on_paste_and_honors_print_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            iso_home = ensure_secure_dir(Path(td) / "home")
            wav_bytes = _build_test_wav(1.2, [(0.1, 0.8, -18.0)])
            saved = save_failed_audio(wav_bytes, rt, label="unit-retry")
            env = {
                "HOME": str(iso_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DISPLAY": ":99",
                "DASHSCOPE_API_KEY": "sk-unit-dummy-000000",
            }
            expected_text = "修复后的终端语音文本"

            # 1. Default `retry` (without --paste): copies persistently to clipboard (clipboard_only=True),
            #    prints ready-to-paste notice on stderr and recovered text on stdout (no auto-paste).
            plat_default = _DummyPlatform(PasteOutcome(True, True, "ok", "ghostty"))
            out0, err0 = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_default),
                mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_DummyAsr(expected_text)),
                redirect_stdout(out0),
                redirect_stderr(err0),
            ):
                rc0 = cli_mod.main(["retry", "unit-retry", "--refiner", "off"])
            self.assertEqual(rc0, 0)
            self.assertEqual(plat_default.deliver_calls, [expected_text])
            self.assertTrue(plat_default.deliver_kwargs[0].get("clipboard_only"))
            self.assertTrue(plat_default.deliver_kwargs[0].get("suppress_beep"))
            self.assertEqual(out0.getvalue().strip(), expected_text)
            self.assertIn(f"[agent-voice-input] copied to clipboard ({len(expected_text)} chars; ready to paste)", err0.getvalue())
            self.assertTrue(saved.is_file())

            # 1b. `retry --no-paste` & `retry --paste --no-paste` stay clipboard-only (last flag wins)
            for extra_flags in (["--no-paste"], ["--paste", "--no-paste"]):
                plat_np = _DummyPlatform(PasteOutcome(True, True, "ok", "ghostty"))
                out_np, err_np = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_np),
                    mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_DummyAsr(expected_text)),
                    redirect_stdout(out_np),
                    redirect_stderr(err_np),
                ):
                    rc_np = cli_mod.main(["retry", "unit-retry", "--refiner", "off", *extra_flags])
                self.assertEqual(rc_np, 0)
                self.assertTrue(plat_np.deliver_kwargs[0].get("clipboard_only"))
                self.assertIn("copied to clipboard", err_np.getvalue())

            # 2. `retry --paste` (and `--no-paste --paste`): auto-pastes (clipboard_only not set), stdout empty
            for paste_flags in (["--paste"], ["--no-paste", "--paste"]):
                plat_pasted = _DummyPlatform(PasteOutcome(True, True, "ok", "ghostty"))
                out1, err1 = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_pasted),
                    mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_DummyAsr(expected_text)),
                    redirect_stdout(out1),
                    redirect_stderr(err1),
                ):
                    rc1 = cli_mod.main(["retry", "unit-retry", "--refiner", "off", *paste_flags])
                self.assertEqual(rc1, 0)
                self.assertEqual(plat_pasted.deliver_calls, [expected_text])
                self.assertNotIn("clipboard_only", plat_pasted.deliver_kwargs[0])
                self.assertEqual(out1.getvalue(), "")
                self.assertIn(f"[agent-voice-input] pasted ({len(expected_text)} chars)", err1.getvalue())

            # 3. `retry --paste --print` when pasted=True: prints recovered text to stdout as well
            plat_print = _DummyPlatform(PasteOutcome(True, True, "ok", "ghostty"))
            out2, err2 = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_print),
                mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_DummyAsr(expected_text)),
                redirect_stdout(out2),
                redirect_stderr(err2),
            ):
                rc2 = cli_mod.main(["retry", "unit-retry", "--refiner", "off", "--paste", "--print"])
            self.assertEqual(rc2, 0)
            self.assertEqual(out2.getvalue().strip(), expected_text)
            self.assertIn("[agent-voice-input] pasted", err2.getvalue())

            # 4. `retry --paste` when focus changed (pasted=False, clipboard=True): still prints to stdout so text is visible
            plat_clip = _DummyPlatform(PasteOutcome(False, True, "focus_changed", "chrome"))
            out3, err3 = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_clip),
                mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_DummyAsr(expected_text)),
                redirect_stdout(out3),
                redirect_stderr(err3),
            ):
                rc3 = cli_mod.main(["retry", "unit-retry", "--refiner", "off", "--paste"])
            self.assertEqual(rc3, 0)
            self.assertEqual(out3.getvalue().strip(), expected_text)
            self.assertIn("copied to clipboard", err3.getvalue())
            self.assertIn("focus_changed", err3.getvalue())

            # 5. `retry --dry-run`: skips delivery/clipboard completely, prints stage summary + text
            plat_dry = _DummyPlatform(PasteOutcome(True, True, "ok", "ghostty"))
            out_dry, err_dry = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_dry),
                mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_DummyAsr(expected_text)),
                redirect_stdout(out_dry),
                redirect_stderr(err_dry),
            ):
                rc_dry = cli_mod.main(["retry", "unit-retry", "--refiner", "off", "--dry-run"])
            self.assertEqual(rc_dry, 0)
            self.assertEqual(plat_dry.deliver_calls, [])
            self.assertEqual(out_dry.getvalue().strip(), expected_text)
            self.assertIn("[stage1]", err_dry.getvalue())

            # 6. `once --file` preserves existing stdout printing contract even when pasted=True
            plat_once = _DummyPlatform(PasteOutcome(True, True, "ok", "ghostty"))
            out4, err4 = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_once),
                mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_DummyAsr(expected_text)),
                redirect_stdout(out4),
                redirect_stderr(err4),
            ):
                rc4 = cli_mod.main(["once", "--file", str(saved), "--refiner", "off"])
            self.assertEqual(rc4, 0)
            self.assertEqual(out4.getvalue().strip(), expected_text)

    @unittest.skipIf(
        os.name == "nt",
        "POSIX-only: /proc, fcntl.flock, os.kill, and unprivileged symlink session registry prune checks",
    )
    def test_prune_stale_session_registry_ttl_live_pid_and_atomic_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            fake_proc = Path(td) / "proc"
            fake_proc.mkdir(parents=True)

            # Live interactive `claude` PID 41001 vs reused non-agent PID 41002 (`bash`) vs headless `claude -p` 41003
            live_dir = fake_proc / "41001"
            live_dir.mkdir()
            (live_dir / "comm").write_text("claude\n", encoding="utf-8")
            (live_dir / "cmdline").write_bytes(b"claude\x00--resume\x00aaaaaaaa-1111-2222-3333-444444444444\x00")

            reused_dir = fake_proc / "41002"
            reused_dir.mkdir()
            (reused_dir / "comm").write_text("bash\n", encoding="utf-8")
            (reused_dir / "cmdline").write_bytes(b"-bash\x00")

            headless_dir = fake_proc / "41003"
            headless_dir.mkdir()
            (headless_dir / "comm").write_text("claude\n", encoding="utf-8")
            (headless_dir / "cmdline").write_bytes(b"claude\x00-p\x00hello\x00")

            now = 1_800_000_000.0
            old_mtime = now - (SESSION_REGISTRY_TTL_SEC + 3600.0)
            fresh_mtime = now - (2 * 86400.0)

            p_fresh_dead = write_session_registry_entry(
                rt, cli="codex", session_id="11111111-aaaa-bbbb-cccc-000000000001", jsonl_path="/tmp/a.jsonl", agent_pid=99991
            )
            os.utime(p_fresh_dead, (fresh_mtime, fresh_mtime))

            p_old_dead = write_session_registry_entry(
                rt, cli="codex", session_id="22222222-aaaa-bbbb-cccc-000000000002", jsonl_path="/tmp/b.jsonl", agent_pid=99992
            )
            os.utime(p_old_dead, (old_mtime, old_mtime))

            p_old_live = write_session_registry_entry(
                rt, cli="claude", session_id="aaaaaaaa-1111-2222-3333-444444444444", jsonl_path="/tmp/c.jsonl", agent_pid=41001
            )
            os.utime(p_old_live, (old_mtime, old_mtime))

            p_old_reused = write_session_registry_entry(
                rt, cli="claude", session_id="33333333-aaaa-bbbb-cccc-000000000003", jsonl_path="/tmp/d.jsonl", agent_pid=41002
            )
            os.utime(p_old_reused, (old_mtime, old_mtime))

            p_old_headless = write_session_registry_entry(
                rt, cli="claude", session_id="44444444-aaaa-bbbb-cccc-000000000004", jsonl_path="/tmp/e.jsonl", agent_pid=41003
            )
            os.utime(p_old_headless, (old_mtime, old_mtime))

            sdir = rt / "sessions"
            p_old_corrupt = sdir / "agy-55555555.json"
            fd_c = os.open(str(p_old_corrupt), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.write(fd_c, b"{broken json")
            os.close(fd_c)
            os.utime(p_old_corrupt, (old_mtime, old_mtime))

            p_old_tmp = sdir / ".codex-deadbeef.123.abc.tmp"
            p_old_tmp.write_text("partial", encoding="utf-8")
            os.chmod(p_old_tmp, 0o600)
            os.utime(p_old_tmp, (now - 900.0, now - 900.0))

            p_fresh_tmp = sdir / ".codex-cafebabe.123.def.tmp"
            p_fresh_tmp.write_text("inflight", encoding="utf-8")
            os.chmod(p_fresh_tmp, 0o600)
            os.utime(p_fresh_tmp, (now - 30.0, now - 30.0))

            outside_target = Path(td) / "outside.json"
            outside_target.write_text("{}", encoding="utf-8")
            p_symlink = sdir / "codex-symlink0.json"
            p_symlink.symlink_to(outside_target)

            removed = prune_stale_session_registry(rt, now_ts=now, proc_root=fake_proc)
            # Removed: p_old_dead, p_old_reused, p_old_headless, p_old_corrupt, p_old_tmp (5 items)
            self.assertEqual(removed, 5)
            self.assertTrue(p_fresh_dead.is_file())
            self.assertTrue(p_old_live.is_file())
            self.assertTrue(p_fresh_tmp.is_file())
            self.assertTrue(outside_target.is_file())
            self.assertFalse(p_old_dead.exists())
            self.assertFalse(p_old_reused.exists())
            self.assertFalse(p_old_headless.exists())
            self.assertFalse(p_old_corrupt.exists())
            self.assertFalse(p_old_tmp.exists())

            # Non-/proc mode (Darwin): live same-user matching CLI is preserved; reused non-CLI PID & cross-user PID are pruned
            rt_mac = ensure_secure_dir(Path(td) / "rt_mac")
            p_mac_live = write_session_registry_entry(
                rt_mac, cli="codex", session_id="66666666-aaaa-bbbb-cccc-000000000006", jsonl_path="/tmp/f.jsonl", agent_pid=55001
            )
            os.utime(p_mac_live, (old_mtime, old_mtime))
            p_mac_reused = write_session_registry_entry(
                rt_mac, cli="codex", session_id="67676767-aaaa-bbbb-cccc-000000000067", jsonl_path="/tmp/f2.jsonl", agent_pid=55002
            )
            os.utime(p_mac_reused, (old_mtime, old_mtime))
            p_mac_ps_timeout = write_session_registry_entry(
                rt_mac, cli="codex", session_id="68686868-aaaa-bbbb-cccc-000000000068", jsonl_path="/tmp/f3.jsonl", agent_pid=55003
            )
            os.utime(p_mac_ps_timeout, (old_mtime, old_mtime))
            p_mac_other_uid = write_session_registry_entry(
                rt_mac, cli="codex", session_id="77777777-aaaa-bbbb-cccc-000000000007", jsonl_path="/tmp/g.jsonl", agent_pid=77777
            )
            os.utime(p_mac_other_uid, (old_mtime, old_mtime))

            def _fake_kill(pid: int, sig: int) -> None:
                del sig
                if pid == 77777:
                    raise PermissionError(1, "Operation not permitted")
                if pid in (55001, 55002, 55003):
                    return
                raise ProcessLookupError(3, "No such process")

            def _fake_ps_info(pid: int) -> tuple[str, int, str, list[str], bool] | None:
                if pid == 55001:
                    return ("codex", 1, "/dev/ttys001", ["codex"], True)
                if pid == 55002:
                    return ("zsh", 1, "/dev/ttys002", ["-zsh"], True)
                return None  # 55003 simulates `ps` transient timeout -> preserved while PID is alive

            with (
                mock.patch("agent_voice_input._os_compat.os.kill", side_effect=_fake_kill),
                mock.patch("agent_voice_input.session_registry.ps_proc_info", side_effect=_fake_ps_info),
            ):
                rem_mac = prune_stale_session_registry(rt_mac, now_ts=now, proc_root=None)
            self.assertEqual(rem_mac, 2)
            self.assertTrue(p_mac_live.is_file())
            self.assertTrue(p_mac_ps_timeout.is_file())
            self.assertFalse(p_mac_reused.exists())
            self.assertFalse(p_mac_other_uid.exists())

            # `write_session_registry_entry` refuses to os.replace without `.registry.lock` shared lock and cleans `.tmp`
            rt_lockfail = ensure_secure_dir(Path(td) / "rt_lockfail")
            with mock.patch("agent_voice_input.session_registry._acquire_registry_flock", return_value=None):
                with self.assertRaises(OSError):
                    write_session_registry_entry(
                        rt_lockfail,
                        cli="claude",
                        session_id="99990000-0000-0000-0000-000000000099",
                        jsonl_path="/tmp/z.jsonl",
                    )
            self.assertEqual(list((rt_lockfail / "sessions").glob("*.tmp")), [])
            self.assertEqual(list((rt_lockfail / "sessions").glob("*.json")), [])

            # `_try_claim_prune_slot` re-reads clock under LOCK_EX so a delayed caller cannot roll back a newer stamp
            from agent_voice_input.session_registry import (
                _touch_prune_stamp_locked,
                _try_claim_prune_slot,
            )

            rt_clock = ensure_secure_dir(Path(td) / "rt_clock")
            sdir_clock = ensure_secure_dir(rt_clock / "sessions")
            _touch_prune_stamp_locked(sdir_clock, 5000.0)
            # Caller A observed stale `now_wall = 1000.0` before pausing, while B already wrote `5000.0`;
            # inside lock, `time.time()` is `5005.0` -> throttled (`False`) and stamp stays `5000.0`!
            with mock.patch("agent_voice_input.session_registry.time.time", return_value=5005.0):
                self.assertFalse(_try_claim_prune_slot(sdir_clock, 1000.0))
            self.assertAlmostEqual((sdir_clock / ".prune.stamp").stat().st_mtime, 5000.0, places=0)

            # Cross-process 1-hour throttle via `.prune.stamp` & `.registry.lock` flock exclusion:
            rt_sub = ensure_secure_dir(Path(td) / "rt_sub")
            sub_code = (
                "import sys; sys.path.insert(0, %r); "
                "from agent_voice_input.session_registry import write_session_registry_entry; "
                "write_session_registry_entry(%r, cli='claude', session_id=sys.argv[1], jsonl_path='/tmp/x.jsonl', agent_pid=99999)"
            ) % (str(_SRC_ROOT), str(rt_sub))
            r_s1 = subprocess.run(
                [sys.executable, "-c", sub_code, "aaaa1111-0000-0000-0000-000000000001"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(r_s1.returncode, 0)
            stale_p = rt_sub / "sessions" / "claude-aaaa1111.json"
            past_wall = time.time() - (SESSION_REGISTRY_TTL_SEC + 7200.0)
            os.utime(stale_p, (past_wall, past_wall))
            # Second separate process within 1 hour must NOT scan/delete `stale_p` because `.prune.stamp` is fresh!
            r_s2 = subprocess.run(
                [sys.executable, "-c", sub_code, "bbbb2222-0000-0000-0000-000000000002"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(r_s2.returncode, 0)
            self.assertTrue(stale_p.is_file(), "cross-process .prune.stamp should throttle prune within 1h")
            # Age `.prune.stamp` past 1h -> next separate process prunes `stale_p`!
            stamp_p = rt_sub / "sessions" / ".prune.stamp"
            old_stamp = time.time() - (SESSION_REGISTRY_PRUNE_INTERVAL_SEC + 60.0)
            os.utime(stamp_p, (old_stamp, old_stamp))
            r_s3 = subprocess.run(
                [sys.executable, "-c", sub_code, "cccc3333-0000-0000-0000-000000000003"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(r_s3.returncode, 0)
            self.assertFalse(stale_p.exists(), "expired .prune.stamp should trigger prune in fresh process")

            # Holding LOCK_SH on `.registry.lock` (simulating concurrent os.replace in hook) prevents prune deletion race
            import fcntl

            p_locked = write_session_registry_entry(
                rt_sub, cli="codex", session_id="dddd4444-0000-0000-0000-000000000004", jsonl_path="/tmp/y.jsonl", agent_pid=99997
            )
            os.utime(p_locked, (past_wall, past_wall))
            sh_fd = os.open(str(rt_sub / "sessions" / ".registry.lock"), os.O_RDWR)
            fcntl.flock(sh_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            try:
                self.assertEqual(prune_stale_session_registry(rt_sub, proc_root=fake_proc), 0)
                self.assertTrue(p_locked.is_file())
            finally:
                fcntl.flock(sh_fd, fcntl.LOCK_UN)
                os.close(sh_fd)
            self.assertEqual(prune_stale_session_registry(rt_sub, proc_root=fake_proc), 1)
            self.assertFalse(p_locked.exists())

            # VoiceInputDaemon.__init__ triggers initial prune using tracker.proc_root
            p_daemon_boot = write_session_registry_entry(
                rt, cli="agy", session_id="88888888-aaaa-bbbb-cccc-000000000008", jsonl_path="/tmp/h.jsonl", agent_pid=88888
            )
            past = time.time() - (SESSION_REGISTRY_TTL_SEC + 7200.0)
            os.utime(p_daemon_boot, (past, past))
            from agent_voice_input.session_ctx import SessionTracker

            iso_home = ensure_secure_dir(Path(td) / "home")
            env = {"HOME": str(iso_home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt), "DASHSCOPE_API_KEY": "sk-unit-dummy"}
            d_boot = VoiceInputDaemon(
                Config(),
                env=env,
                runtime_dir=rt,
                platform=_DummyPlatform(),
                asr_provider=_DummyAsr(),
                refiner=NoopRefiner(),
                tracker=SessionTracker(env=env, runtime_dir=rt, proc_root=fake_proc),
            )
            try:
                self.assertFalse(p_daemon_boot.exists())
            finally:
                d_boot.close()

    def test_audio_proc_sparse_sigh_filter_vs_short_speech_and_whisper(self) -> None:
        acfg = AudioConfig()

        # 1. Scattered ambient clicks / sighs across 28.8s (~0.86s total voiced = 3.0%, max 1.5s window < 0.36s, conc < 0.42) -> blocked!
        scattered_bursts = [(1.0 + idx * 1.5, 0.048, -22.0) for idx in range(18)]
        wav_scattered = _build_test_wav(28.8, scattered_bursts)
        res_scattered = process_wav(wav_scattered, acfg)
        self.assertFalse(res_scattered.passed)
        self.assertEqual(res_scattered.reason, "silence")
        self.assertFalse(res_scattered.all_zero)
        self.assertGreater(res_scattered.voiced_sec, 0.7)

        # 2. Single faint breath barely crossing -50 dBFS (-46 dBFS < -40 dBFS clear-peak threshold) in 20s silence -> blocked!
        wav_faint_sigh = _build_test_wav(20.0, [(10.0, 0.22, -46.0)])
        res_faint = process_wav(wav_faint_sigh, acfg)
        self.assertFalse(res_faint.passed)
        self.assertEqual(res_faint.reason, "silence")
        self.assertFalse(res_faint.all_zero)

        # 3. Short clip (< 8.0s) quick command ("OK" / "好", 0.5s total with 0.18s voiced, and 4.0s with 0.16s voiced) -> 100% passed!
        for dur_s, burst_s in ((0.5, 0.18), (4.0, 0.16)):
            wav_short = _build_test_wav(dur_s, [(0.1, burst_s, -24.0)])
            res_short = process_wav(wav_short, acfg)
            self.assertTrue(res_short.passed, f"short clip {dur_s}s should pass")
            self.assertEqual(res_short.reason, "ok")

        # 4. 28s silent thinking + 0.70s short phrase at end (ratio ~2.5% < 5%, max_win >= 0.45s) -> 100% passed!
        wav_think_phrase = _build_test_wav(28.0, [(26.5, 0.70, -24.0)])
        res_phrase = process_wav(wav_think_phrase, acfg)
        self.assertTrue(res_phrase.passed)
        self.assertEqual(res_phrase.reason, "ok")

        # 5. 28s silent thinking + crisp single word ("好"/"行", 0.25s voiced, plus tiny earlier click: conc > 0.80 >= 0.65 & clear peak) -> 100% passed!
        wav_think_word = _build_test_wav(28.0, [(5.0, 0.03, -30.0), (27.1, 0.25, -18.0)])
        res_word = process_wav(wav_think_word, acfg)
        self.assertTrue(res_word.passed)
        self.assertEqual(res_word.reason, "ok")

        # 6. Continuous quiet whisper (12.0s, -46 dBFS, 25% voiced >= 5%) -> bypasses sparse gate & preserves high whisper gain!
        whisper_bursts = [(idx * 0.5, 0.125, -46.0) for idx in range(24)]
        wav_whisper = _build_test_wav(12.0, whisper_bursts)
        res_whisper = process_wav(wav_whisper, acfg)
        self.assertTrue(res_whisper.passed)
        self.assertEqual(res_whisper.reason, "ok")
        self.assertGreater(res_whisper.gain_db, 20.0)

        # 7. Exact 5% integer boundary (128,020 total samples with 6,401 voiced: 6401*20 = 128020 >= total) -> bypasses sparse gate!
        exact_samples = array.array("h", [0]) * 128_020
        for idx in range(6_401):
            exact_samples[(idx * 20) % 128_020] = 200  # ~ -44.3 dBFS (> -50 dBFS, < -40 dBFS)
        wav_exact5 = pack_pcm16_mono_wav(exact_samples, sample_rate=TARGET_SAMPLE_RATE)
        res_exact5 = process_wav(wav_exact5, acfg)
        self.assertTrue(res_exact5.passed)
        self.assertEqual(res_exact5.reason, "ok")

        # 8. High floor_dbfs (-6 dBFS, target -3 dBFS) where floor+10dB exceeds 0 dBFS: clear focused phrase still passes!
        high_floor_cfg = AudioConfig(floor_dbfs=-6.0, target_dbfs=-3.0)
        wav_high_floor = _build_test_wav(12.0, [(10.5, 0.50, -3.5)])
        res_high_floor = process_wav(wav_high_floor, high_floor_cfg)
        self.assertTrue(res_high_floor.passed)
        self.assertEqual(res_high_floor.reason, "ok")

        # 8b. Near-0dBFS reachable clear-peak boundary: floor_dbfs=-10.05 (floor+10dB = -0.05dBFS < 0dBFS),
        # 10s with 0.2s burst at amplitude 15000 (~ -6.8dBFS < -0.05dBFS) must still be gated by clear-peak check!
        sub_zero_samples = array.array("h", [0]) * (10 * TARGET_SAMPLE_RATE)
        for i in range(int(0.2 * TARGET_SAMPLE_RATE)):
            sub_zero_samples[16000 + i] = 15000 if (i % 2 == 0) else -15000
        wav_sub_zero = pack_pcm16_mono_wav(sub_zero_samples, sample_rate=TARGET_SAMPLE_RATE)
        res_sub_zero = process_wav(wav_sub_zero, AudioConfig(floor_dbfs=-10.05, target_dbfs=-3.0))
        self.assertFalse(res_sub_zero.passed)
        self.assertEqual(res_sub_zero.reason, "silence")

    def test_win_shim_ascii_and_ci_packaging_contracts(self) -> None:
        win_sources = list_win_shim_sources()
        self.assertGreaterEqual(len(win_sources), 7)
        for src_path in win_sources:
            raw_shim = src_path.read_bytes()
            self.assertFalse(raw_shim.startswith(b"\xef\xbb\xbf"), f"{src_path.name} must not have UTF-8 BOM")
            non_ascii = [b for b in raw_shim if b > 0x7F]
            self.assertEqual(non_ascii, [], f"{src_path.name} must remain strictly 7-bit ASCII")
        shim_txt = read_win_shim_source()
        self.assertIn("BuildPasteChordInputs", shim_txt)
        self.assertIn("RunHeadlessSelfCheck", shim_txt)
        self.assertIn('$Mode -eq "self-check"', shim_txt)

        with self.assertRaises(ValueError):
            run_win_shim_self_check("bridge")
        with mock.patch("agent_voice_input.platform_wsl.os.path.isfile", return_value=False):
            ok_ps, payload_ps, err_ps = run_win_shim_self_check("self-check")
        self.assertFalse(ok_ps)
        self.assertEqual(payload_ps, {})
        self.assertIn("PowerShell not found", err_ps)

        ci_txt = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        pub_txt = (_REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
        pkg_check_txt = (_REPO_ROOT / "scripts" / "check_package.py").read_text(encoding="utf-8")

        def _extract_job_block(wf_text: str, job_name: str) -> str:
            wf_lines = wf_text.splitlines()
            start = next(i for i, ln in enumerate(wf_lines) if ln == f"  {job_name}:")
            out = [wf_lines[start]]
            for ln in wf_lines[start + 1 :]:
                if ln.startswith("  ") and not ln.startswith("    ") and ln.strip().endswith(":"):
                    break
                out.append(ln)
            return "\n".join(out)

        ci_header = ci_txt.split("\njobs:\n", 1)[0]
        self.assertIn("permissions:\n  contents: read", ci_header)
        self.assertNotIn("contents: write", ci_header)
        self.assertNotIn("id-token: write", ci_header)
        self.assertIn("workflow_call:", ci_txt)
        self.assertIn("reusable_call:", ci_txt)
        self.assertNotIn("github.event_name != 'workflow_call'", ci_txt)
        self.assertNotIn("github.event_name == 'workflow_call'", ci_txt)
        self.assertNotIn("inputs.upload_dist_artifact != false", ci_txt)
        ci_dispatch_block = ci_txt.split("workflow_dispatch:", 1)[1].split("workflow_call:", 1)[0]
        self.assertNotIn("reusable_call:", ci_dispatch_block)

        def _extract_step_block(job_block: str, step_name: str) -> str:
            jb_lines = job_block.splitlines()
            needle = f"      - name: {step_name}"
            start = next(i for i, ln in enumerate(jb_lines) if ln == needle)
            out = [jb_lines[start]]
            for ln in jb_lines[start + 1 :]:
                if ln.startswith("      - name: "):
                    break
                out.append(ln)
            return "\n".join(out)

        # Per-job & per-step assertions prevent a single consumer from silently dropping its guard
        ci_changes = _extract_job_block(ci_txt, "changes")
        ci_pkg = _extract_job_block(ci_txt, "package-check")
        ci_test = _extract_job_block(ci_txt, "test")
        ci_win_shim = _extract_job_block(ci_txt, "win-shim")
        ci_inst_native = _extract_job_block(ci_txt, "install-sh-native")
        ci_inst_containers = _extract_job_block(ci_txt, "install-sh-containers")

        self.assertIn("REUSABLE_CALL: ${{ inputs.reusable_call == true && 'true' || 'false' }}", ci_changes)
        self.assertIn('if [ "$REUSABLE_CALL" = "true" ]; then\n            docs_only="false"', ci_changes)
        self.assertIn("macos-15", ci_changes)

        ci_pkg_upload = _extract_step_block(ci_pkg, "Upload built distributions")
        self.assertIn('if: "!inputs.reusable_call || inputs.upload_dist_artifact"', ci_pkg_upload)
        self.assertIn("actions/upload-artifact@v4", ci_pkg_upload)
        self.assertIn("scripts/check_package.py", ci_pkg)
        self.assertIn("twine check", ci_pkg)

        ci_test_dl = _extract_step_block(ci_test, "Download built distributions for wheel smoke (Linux & macOS)")
        ci_test_smoke = _extract_step_block(ci_test, "Out-of-tree wheel install smoke test (Linux & macOS)")
        ci_test_shell = _extract_step_block(ci_test, "Static check shell scripts (macOS)")
        ci_test_mac_inst = _extract_step_block(
            ci_test, "Dry-run and isolated minimal-PATH cold-start install via install.sh (macOS)"
        )
        self.assertIn(
            "if: matrix.python-version == '3.12' && (!inputs.reusable_call || inputs.upload_dist_artifact)",
            ci_test_dl,
        )
        self.assertIn(
            "if: matrix.python-version == '3.12' && (!inputs.reusable_call || inputs.upload_dist_artifact)",
            ci_test_smoke,
        )
        self.assertIn("scripts/smoke_wheel.py", ci_test_smoke)
        self.assertIn(
            "if: runner.os == 'macOS' && (!inputs.reusable_call || inputs.run_external_installers)",
            ci_test_mac_inst,
        )
        self.assertIn("shellcheck -s sh integrations/remote/remote-title-hook.sh", ci_test_shell)
        self.assertIn("shellcheck -s bash integrations/claude/voice-title.sh", ci_test_shell)

        self.assertIn(
            "if: needs.changes.outputs.docs_only != 'true' && (!inputs.reusable_call || inputs.upload_dist_artifact)",
            ci_win_shim,
        )
        ci_win_uv = _extract_step_block(ci_win_shim, "Prepare uv for offline install.ps1 wheel test (Windows)")
        ci_win_ps1 = _extract_step_block(ci_win_shim, "Offline install.ps1 / uninstall.ps1 local wheel round-trip (Windows)")
        self.assertIn('if: "!inputs.reusable_call || inputs.run_external_installers"', ci_win_uv)
        self.assertIn('if: "!inputs.reusable_call || inputs.run_external_installers"', ci_win_ps1)
        self.assertIn("Get-Command uv -ErrorAction Stop", ci_win_ps1)
        self.assertIn('if ($inst.installer -ne "uv")', ci_win_ps1)
        self.assertIn("install.ps1 -SourceDir $whlPath -NoService -SkipDoctor -Json", ci_win_ps1)
        self.assertIn("uninstall.ps1 -Json", ci_win_ps1)
        self.assertIn("scripts/smoke_wheel.py", ci_win_shim)
        self.assertIn("windows-latest", ci_win_shim)
        self.assertIn("-Mode self-check", ci_win_shim)

        self.assertIn(
            "if: needs.changes.outputs.docs_only != 'true' && (!inputs.reusable_call || inputs.run_external_installers)",
            ci_inst_native,
        )
        ci_inst_shell = _extract_step_block(
            ci_inst_native, "Static check shell scripts (POSIX sh, dash, bash, shellcheck)"
        )
        self.assertIn("shellcheck -s sh integrations/remote/remote-title-hook.sh", ci_inst_shell)
        self.assertIn("shellcheck -s bash integrations/claude/voice-title.sh", ci_inst_shell)
        self.assertIn(
            "if: needs.changes.outputs.docs_only != 'true' && (!inputs.reusable_call || inputs.run_external_installers)",
            ci_inst_containers,
        )
        self.assertNotIn("runs-on: macos-latest", ci_txt)

        pub_header = pub_txt.split("\njobs:\n", 1)[0]
        pub_verify = _extract_job_block(pub_txt, "verify")
        pub_publish = _extract_job_block(pub_txt, "publish")
        pub_post_verify = _extract_job_block(pub_txt, "post-publish-verify")
        pub_release = _extract_job_block(pub_txt, "github-release")
        self.assertNotIn("id-token: write", pub_header)
        self.assertNotIn("id-token: write", pub_verify)
        self.assertNotIn("id-token: write", pub_post_verify)
        self.assertNotIn("contents: write", pub_post_verify)
        self.assertIn("permissions:\n      contents: read\n    steps:", pub_post_verify)
        self.assertNotIn("id-token: write", pub_release)
        self.assertIn("id-token: write", pub_publish)
        self.assertIn("uses: ./.github/workflows/ci.yml", pub_verify)
        self.assertIn("reusable_call: true", pub_verify)
        self.assertIn("run_external_installers: false", pub_verify)
        self.assertIn("upload_dist_artifact: true", pub_verify)
        self.assertIn("check_release_tag:", pub_verify)
        def _norm_ws(s: str) -> str:
            return " ".join(s.split())

        pub_publish_norm = _norm_ws(pub_publish)
        pub_post_verify_norm = _norm_ws(pub_post_verify)
        pub_release_norm = _norm_ws(pub_release)
        self.assertIn(
            "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') && !cancelled() && !failure() && needs.verify.result == 'success'",
            pub_publish_norm,
        )
        self.assertNotIn("always()", pub_publish_norm)
        self.assertIn("needs: publish", pub_post_verify)
        self.assertIn(
            "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') && !cancelled() && !failure() && needs.publish.result == 'success'",
            pub_post_verify_norm,
        )
        self.assertNotIn("always()", pub_post_verify_norm)
        self.assertIn("continue-on-error: true", pub_post_verify)
        self.assertIn("https://pypi.org/pypi/agent-voice-input/", pub_post_verify)
        self.assertIn("sha256", pub_post_verify)
        self.assertIn("needs: publish", pub_release)
        self.assertNotIn("post-publish-verify", pub_release)
        self.assertIn(
            "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') && !cancelled() && !failure() && needs.publish.result == 'success'",
            pub_release_norm,
        )
        self.assertNotIn("always()", pub_release_norm)
        self.assertIn("scripts/check_package.py", pub_release)
        self.assertNotIn("runs-on: macos-latest", pub_txt)
        self.assertIn("agent_voice_input/mac_shim/BridgeMain.swift", pkg_check_txt)
        self.assertIn("agent_voice_input/win_shim/NativeBridge.cs", pkg_check_txt)
        self.assertIn("agent_voice_input/_remote_probe.py", pkg_check_txt)
        self.assertIn("agent_voice_input/remote_ssh.py", pkg_check_txt)
        for mod_rel in (
            "agent_voice_input/http_transport.py",
            "agent_voice_input/llm_common.py",
            "agent_voice_input/platform_common.py",
            "agent_voice_input/workspace_ctx.py",
        ):
            self.assertIn(mod_rel, pkg_check_txt)
        self.assertIn("/src/agent_voice_input/mac_shim/BridgeMain.swift", pkg_check_txt)
        self.assertIn("/src/agent_voice_input/_remote_probe.py", pkg_check_txt)
        self.assertIn("/src/agent_voice_input/remote_ssh.py", pkg_check_txt)
        self.assertIn("/docs/architecture/context-routing.md", pkg_check_txt)
        self.assertIn("/CHANGELOG.md", pkg_check_txt)
        self.assertIn("/ROADMAP.md", pkg_check_txt)


if __name__ == "__main__":
    unittest.main()
