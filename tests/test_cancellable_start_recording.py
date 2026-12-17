"""Deterministic race tests for Phase 2A cancellable start_recording across macOS, WSL2, and Linux."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock

from agent_voice_input.cancel import CancelToken, OperationCancelled
from agent_voice_input.config import AudioConfig, Config
from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder
from agent_voice_input.platform_common import (
    MicrophoneUnavailableError,
    _ShimWriter,
)
from agent_voice_input.platform_linux import LinuxPlatform
from agent_voice_input.platform_macos import MACOS_FFMPEG_STARTUP_TIMEOUT_SEC, MacOSPlatform
from agent_voice_input.platform_wsl import WSL_PULSE_FFMPEG_STARTUP_TIMEOUT_SEC, WslPlatform


def _wait_for_pid_file(pid_file: Path, timeout_sec: float = 3.0) -> int:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if pid_file.exists():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                return int(raw)
        time.sleep(0.01)
    raise AssertionError(f"child process did not write PID file {pid_file} within {timeout_sec}s")


def _assert_pid_dead(tc: unittest.TestCase, pid: int, timeout_sec: float = 1.5) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        time.sleep(0.01)
    tc.fail(f"orphan subprocess pid={pid} is still alive after cancel cleanup")


def _hanging_child_cmd(pid_file: Path) -> list[str]:
    code = (
        "import os, pathlib, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(30.0)\n"
    )
    return [sys.executable, "-c", code]


def _pcm_then_sleep_cmd(pid_file: Path) -> list[str]:
    code = (
        "import os, pathlib, sys, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "os.write(1, b'\\x01\\x00' * 1600)\n"
        "sys.stdout.flush()\n"
        "time.sleep(30.0)\n"
    )
    return [sys.executable, "-c", code]


class _FakePipeShimProc:
    """Minimal Popen-like shim process backed by real OS pipes so _ShimWriter & _shim_reader run natively."""

    def __init__(self) -> None:
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.stdin = os.fdopen(in_w, "w", encoding="utf-8", buffering=1)
        self.stdout = os.fdopen(out_r, "r", encoding="utf-8", buffering=1)
        self.peer_in = os.fdopen(in_r, "r", encoding="utf-8", buffering=1)
        self.peer_out = os.fdopen(out_w, "w", encoding="utf-8", buffering=1)
        self._rc: int | None = None

    def poll(self) -> int | None:
        return self._rc

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        if self._rc is None:
            self._rc = 0
        return self._rc

    def terminate(self) -> None:
        self._rc = -15
        self._close_peer()

    def kill(self) -> None:
        self._rc = -9
        self._close_peer()

    def _close_peer(self) -> None:
        for f in (self.peer_out, self.peer_in):
            try:
                f.close()
            except Exception:
                pass

    def close_all(self) -> None:
        self._close_peer()
        for f in (self.stdin, self.stdout):
            try:
                f.close()
            except Exception:
                pass


class TestMacOSCancellableStartRecording(unittest.TestCase):
    def _make_platform(
        self,
        tmp: Path,
        *,
        mic_auth: str = "authorized",
        cmd_factory: Any = None,
    ) -> MacOSPlatform:
        audio_st = {
            "hal_ok": True,
            "has_input": True,
            "input_count": 1,
            "default_uid": "built-in:mic",
            "default_name": "Built-in Mic",
            "alive_uids": ["built-in:mic"],
            "mic_auth": mic_auth,
            "has_graphic_session": True,
            "is_remote_session": False,
        }
        plat = MacOSPlatform(
            Config(audio=AudioConfig(tail_drain_sec=0.0)),
            env={"HOME": str(tmp)},
            cache_dir=tmp / "cache",
        )
        if cmd_factory is not None:
            plat._ff_rec = FfmpegWavRecorder(cmd_factory=cmd_factory)
        plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
        plat._shim_rpc = (  # type: ignore[method-assign]
            lambda payload, timeout_sec=0.8, **_kw: {"ok": True, "reply": True, "audio_status": dict(audio_st)}
            if payload.get("cmd") == "audio_status"
            else {"ok": True}
        )
        return plat

    def test_macos_cancel_during_regular_first_frame_wait_reaps_ffmpeg_and_clears_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-mac-c1-") as td:
            tmp = Path(td)
            pid_file = tmp / "child.pid"
            seen_timeouts: list[float] = []
            orig_start = FfmpegWavRecorder.start

            def _spy_start(rec_self: FfmpegWavRecorder, *a: Any, **kw: Any) -> None:
                seen_timeouts.append(float(kw.get("startup_timeout_sec", 0.0)))
                return orig_start(rec_self, *a, **kw)

            plat = self._make_platform(tmp, mic_auth="authorized", cmd_factory=lambda _f, _s: _hanging_child_cmd(pid_file))
            tok = CancelToken()
            outcome: dict[str, Any] = {}

            def _worker() -> None:
                t0 = time.monotonic()
                try:
                    plat.start_recording(tmp / "rt", seq_id=11, cancel_token=tok)
                except BaseException as exc:
                    outcome["exc"] = exc
                outcome["elapsed_after_cancel"] = time.monotonic() - outcome.get("cancel_ts", t0)

            try:
                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_start):
                    th = threading.Thread(target=_worker, daemon=True)
                    th.start()
                    child_pid = _wait_for_pid_file(pid_file)
                    outcome["cancel_ts"] = time.monotonic()
                    self.assertTrue(tok.cancel("user_cancel"))
                    th.join(timeout=3.0)
                    self.assertFalse(th.is_alive())
                self.assertEqual(seen_timeouts, [MACOS_FFMPEG_STARTUP_TIMEOUT_SEC])
                self.assertIsInstance(outcome.get("exc"), OperationCancelled)
                self.assertEqual(outcome["exc"].reason, "user_cancel")
                self.assertLess(outcome["elapsed_after_cancel"], 2.0)
                self.assertFalse(plat.is_recording)
                self.assertIsNone(plat._cur_session)
                self.assertEqual(plat._spawning_recs, {})
                _assert_pid_dead(self, child_pid)
            finally:
                plat.close()

    def test_macos_cancel_during_15s_tcc_permission_wait_exits_immediately(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-mac-tcc-") as td:
            tmp = Path(td)
            pid_file = tmp / "child_tcc.pid"
            seen_timeouts: list[float] = []
            orig_start = FfmpegWavRecorder.start

            def _spy_start(rec_self: FfmpegWavRecorder, *a: Any, **kw: Any) -> None:
                seen_timeouts.append(float(kw.get("startup_timeout_sec", 0.0)))
                return orig_start(rec_self, *a, **kw)

            plat = self._make_platform(
                tmp, mic_auth="not_determined", cmd_factory=lambda _f, _s: _hanging_child_cmd(pid_file)
            )
            tok = CancelToken()
            outcome: dict[str, Any] = {}

            def _worker() -> None:
                try:
                    plat.start_recording(tmp / "rt", seq_id=12, cancel_token=tok)
                except BaseException as exc:
                    outcome["exc"] = exc
                outcome["elapsed_after_cancel"] = time.monotonic() - outcome.get("cancel_ts", time.monotonic())

            try:
                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_start):
                    th = threading.Thread(target=_worker, daemon=True)
                    th.start()
                    child_pid = _wait_for_pid_file(pid_file)
                    outcome["cancel_ts"] = time.monotonic()
                    self.assertTrue(tok.cancel("user_cancel"))
                    th.join(timeout=3.0)
                    self.assertFalse(th.is_alive())
                self.assertEqual(seen_timeouts, [15.0])
                self.assertIsInstance(outcome.get("exc"), OperationCancelled)
                self.assertEqual(outcome["exc"].reason, "user_cancel")
                self.assertLess(outcome["elapsed_after_cancel"], 2.0)
                self.assertFalse(plat.is_recording)
                self.assertIsNone(plat._cur_session)
                self.assertEqual(plat._spawning_recs, {})
                _assert_pid_dead(self, child_pid)
            finally:
                plat.close()

    def test_macos_cancel_pre_cancelled_and_post_first_frame_race(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-mac-race-") as td:
            tmp = Path(td)
            spawn_count = 0
            pid_file = tmp / "post.pid"

            def _factory(_f: str, _s: str) -> list[str]:
                nonlocal spawn_count
                spawn_count += 1
                return _pcm_then_sleep_cmd(pid_file)

            plat = self._make_platform(tmp, mic_auth="authorized", cmd_factory=_factory)
            try:
                # 1. Pre-cancelled short-circuits before spawning FFmpeg.
                pre_tok = CancelToken()
                pre_tok.cancel("pre_cancel")
                with self.assertRaises(OperationCancelled) as cm_pre:
                    plat.start_recording(tmp / "rt", seq_id=1, cancel_token=pre_tok)
                self.assertEqual(cm_pre.exception.reason, "pre_cancel")
                self.assertEqual(spawn_count, 0)
                self.assertFalse(plat.is_recording)

                # 2. Cancel right after first-frame verification returns, before _cur_session commit.
                post_tok = CancelToken()
                orig_check = plat._check_selected_input_disconnected
                calls = 0

                def _cancel_on_phase2(*a: Any, **kw: Any) -> tuple[bool, bool, int]:
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        post_tok.cancel("post_race")
                    return orig_check(*a, **kw)

                with mock.patch.object(plat, "_check_selected_input_disconnected", side_effect=_cancel_on_phase2):
                    with self.assertRaises(OperationCancelled) as cm_post:
                        plat.start_recording(tmp / "rt", seq_id=2, cancel_token=post_tok)
                self.assertEqual(cm_post.exception.reason, "post_race")
                child_pid = _wait_for_pid_file(pid_file)
                _assert_pid_dead(self, child_pid)
                self.assertFalse(plat.is_recording)
                self.assertIsNone(plat._cur_session)
                self.assertEqual(plat._spawning_recs, {})
            finally:
                plat.close()

    def test_macos_cancel_during_audio_status_shim_rpc_wakes_immediately(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-mac-rpc-") as td:
            tmp = Path(td)
            proc = _FakePipeShimProc()
            plat = MacOSPlatform(
                Config(audio=AudioConfig(tail_drain_sec=0.0)),
                env={"HOME": str(tmp)},
                cache_dir=tmp / "cache",
            )
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
            writer = _ShimWriter(proc)  # type: ignore[arg-type]
            plat._shim = proc  # type: ignore[assignment]
            plat._shim_writer = writer
            plat._spawned_shim = proc  # type: ignore[assignment]
            plat._spawned_ready = True
            plat._ready.set()

            got_audio_status = threading.Event()

            def _drain_peer() -> None:
                try:
                    for raw in proc.peer_in:
                        msg = json.loads(raw)
                        if msg.get("cmd") == "audio_status":
                            got_audio_status.set()
                except Exception:
                    pass

            peer_th = threading.Thread(target=_drain_peer, daemon=True)
            peer_th.start()

            tok = CancelToken()
            outcome: dict[str, Any] = {}

            def _run() -> None:
                try:
                    plat.start_recording(tmp / "rt", seq_id=3, cancel_token=tok)
                except BaseException as exc:
                    outcome["exc"] = exc
                outcome["elapsed"] = time.monotonic() - outcome.get("cancel_ts", time.monotonic())

            try:
                th = threading.Thread(target=_run, daemon=True)
                th.start()
                self.assertTrue(got_audio_status.wait(timeout=2.0))
                outcome["cancel_ts"] = time.monotonic()
                tok.cancel("rpc_cancel")
                th.join(timeout=3.0)
                self.assertFalse(th.is_alive())
                self.assertIsInstance(outcome.get("exc"), OperationCancelled)
                self.assertEqual(outcome["exc"].reason, "rpc_cancel")
                self.assertLess(outcome["elapsed"], 1.0)
                self.assertFalse(plat.is_recording)
            finally:
                plat.close()
                proc.close_all()
                peer_th.join(timeout=3.0)


class TestWslCancellableStartRecording(unittest.TestCase):
    def _attach_fake_shim(self, plat: WslPlatform) -> tuple[_FakePipeShimProc, _ShimWriter, threading.Thread]:
        proc = _FakePipeShimProc()
        writer = _ShimWriter(proc)  # type: ignore[arg-type]
        plat._shim = proc  # type: ignore[assignment]
        plat._shim_writer = writer
        plat._live_writers[id(proc)] = writer
        plat._spawned_shim = proc  # type: ignore[assignment]
        plat._spawned_ready = True
        plat._ready.set()
        reader_th = threading.Thread(target=plat._shim_reader, args=(proc, None), daemon=True)
        setattr(proc, "_shim_reader_th", reader_th)
        reader_th.start()
        return proc, writer, reader_th

    def test_wsl_cancel_after_rec_start_sent_enqueues_discard_on_original_writer_and_never_falls_back_to_pulse(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-wsl-c1-") as td:
            tmp = Path(td)
            plat = WslPlatform(Config(audio=AudioConfig(wsl_source="auto")), env={"HOME": str(tmp)})
            plat._use_winmm = True
            proc1, writer1, reader1 = self._attach_fake_shim(plat)
            proc2 = _FakePipeShimProc()
            writer2 = _ShimWriter(proc2)  # type: ignore[arg-type]

            frames_on_w1: list[dict[str, Any]] = []
            rec_start_seen = threading.Event()
            discard_seen = threading.Event()

            def _read_w1() -> None:
                try:
                    for raw in proc1.peer_in:
                        msg = json.loads(raw)
                        frames_on_w1.append(msg)
                        if msg.get("cmd") == "rec_start":
                            rec_start_seen.set()
                        elif msg.get("cmd") == "rec_stop" and msg.get("discard") is True:
                            discard_seen.set()
                except Exception:
                    pass

            peer_th = threading.Thread(target=_read_w1, daemon=True)
            peer_th.start()

            pulse_calls: list[Any] = []
            tok = CancelToken()
            outcome: dict[str, Any] = {}

            def _run() -> None:
                try:
                    plat.start_recording(tmp / "rt", seq_id=21, cancel_token=tok)
                except BaseException as exc:
                    outcome["exc"] = exc
                outcome["elapsed"] = time.monotonic() - outcome.get("cancel_ts", time.monotonic())

            try:
                with mock.patch.object(
                    plat._ff_rec, "start", side_effect=lambda *a, **kw: pulse_calls.append((a, kw))
                ):
                    th = threading.Thread(target=_run, daemon=True)
                    th.start()
                    self.assertTrue(rec_start_seen.wait(timeout=2.0))
                    # Swap current shim writer to a newer generation before cancel to prove discard
                    # targets original writer1, NOT the newer writer2.
                    with plat._shim_lock:
                        plat._shim = proc2  # type: ignore[assignment]
                        plat._shim_writer = writer2
                    outcome["cancel_ts"] = time.monotonic()
                    self.assertTrue(tok.cancel("user_cancel"))
                    th.join(timeout=3.0)
                    self.assertFalse(th.is_alive())

                self.assertIsInstance(outcome.get("exc"), OperationCancelled)
                self.assertEqual(outcome["exc"].reason, "user_cancel")
                self.assertLess(outcome["elapsed"], 1.0)
                self.assertEqual(pulse_calls, [], "must NEVER fall back to Pulse on cancel")
                self.assertFalse(plat.is_recording)
                self.assertEqual(plat._rec_mode, "")
                self.assertFalse(plat._winmm_starting)
                self.assertIsNone(plat._rec_writer)

                self.assertTrue(discard_seen.wait(timeout=2.0), f"expected rec_stop discard on writer1, got {frames_on_w1}")
                start_frame = next(f for f in frames_on_w1 if f.get("cmd") == "rec_start")
                discard_frame = next(
                    f for f in frames_on_w1 if f.get("cmd") == "rec_stop" and f.get("discard") is True
                )
                self.assertEqual(discard_frame["rec_gen"], start_frame["rec_gen"])
            finally:
                writer1.close(send_quit=False)
                writer2.close(send_quit=False)
                plat.close()
                proc1.close_all()
                proc2.close_all()
                reader1.join(timeout=3.0)
                peer_th.join(timeout=3.0)

    def test_wsl_cancel_before_rec_start_sent_does_not_discard_or_fallback_to_pulse(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-wsl-c2-") as td:
            tmp = Path(td)
            plat = WslPlatform(Config(audio=AudioConfig(wsl_source="auto")), env={"HOME": str(tmp)})
            plat._use_winmm = True
            pulse_calls: list[Any] = []
            discard_calls: list[Any] = []

            try:
                # 1. Pre-cancelled short-circuits immediately.
                pre_tok = CancelToken()
                pre_tok.cancel("pre_cancel")
                with (
                    mock.patch.object(plat, "_enqueue_wasapi_discard", side_effect=lambda *a: discard_calls.append(a)),
                    mock.patch.object(plat._ff_rec, "start", side_effect=lambda *a, **kw: pulse_calls.append(a)),
                ):
                    with self.assertRaises(OperationCancelled) as cm_pre:
                        plat.start_recording(tmp / "rt", seq_id=1, cancel_token=pre_tok)
                self.assertEqual(cm_pre.exception.reason, "pre_cancel")
                self.assertEqual(discard_calls, [])
                self.assertEqual(pulse_calls, [])
                self.assertFalse(plat.is_recording)

                # 2. Cancelled during _ensure_shim ready wait (shim started but never prints ready).
                pid_file = tmp / "shim_wait.pid"
                plat._shim_ready_timeout = 10.0
                plat._build_shim_cmd = lambda *, stop_evt=None: _hanging_child_cmd(pid_file)  # type: ignore[method-assign]
                tok = CancelToken()
                outcome: dict[str, Any] = {}

                def _run() -> None:
                    try:
                        plat.start_recording(tmp / "rt", seq_id=2, cancel_token=tok)
                    except BaseException as exc:
                        outcome["exc"] = exc
                    outcome["elapsed"] = time.monotonic() - outcome.get("cancel_ts", time.monotonic())

                with (
                    mock.patch.object(plat, "_enqueue_wasapi_discard", side_effect=lambda *a: discard_calls.append(a)),
                    mock.patch.object(plat._ff_rec, "start", side_effect=lambda *a, **kw: pulse_calls.append(a)),
                ):
                    th = threading.Thread(target=_run, daemon=True)
                    th.start()
                    shim_pid = _wait_for_pid_file(pid_file)
                    outcome["cancel_ts"] = time.monotonic()
                    tok.cancel("ensure_cancel")
                    th.join(timeout=3.0)
                    self.assertFalse(th.is_alive())

                self.assertIsInstance(outcome.get("exc"), OperationCancelled)
                self.assertEqual(outcome["exc"].reason, "ensure_cancel")
                self.assertLess(outcome["elapsed"], 2.0)
                self.assertEqual(discard_calls, [], "must not discard when rec_start was never sent")
                self.assertEqual(pulse_calls, [], "must not fall back to Pulse when cancelled")
                self.assertFalse(plat.is_recording)
            finally:
                plat.close()
            # Closing the platform must still cleanly reap the background-spawning shim (no orphan).
            _assert_pid_dead(self, shim_pid)

    def test_wsl_cancel_on_rec_start_ok_race_enqueues_discard_and_raises(self) -> None:
        reply_sent = threading.Event()

        class _CancelOnRpcUnregisterToken(CancelToken):
            def unregister_abort(self, hook_id: int) -> None:
                super().unregister_abort(hook_id)
                if hook_id and reply_sent.is_set():
                    self.cancel("late_ok_cancel")

        with tempfile.TemporaryDirectory(prefix="avi-wsl-okrace-") as td:
            tmp = Path(td)
            plat = WslPlatform(Config(audio=AudioConfig(wsl_source="auto")), env={"HOME": str(tmp)})
            plat._use_winmm = True
            proc, writer, reader = self._attach_fake_shim(plat)
            frames: list[dict[str, Any]] = []
            discard_seen = threading.Event()
            tok = _CancelOnRpcUnregisterToken()

            def _peer() -> None:
                try:
                    for raw in proc.peer_in:
                        msg = json.loads(raw)
                        frames.append(msg)
                        if msg.get("cmd") == "rec_start":
                            reply = {"type": "reply", "reply": "rec_start", "seq_id": msg["seq_id"], "ok": True}
                            reply_sent.set()
                            proc.peer_out.write(json.dumps(reply) + "\n")
                            proc.peer_out.flush()
                        elif msg.get("cmd") == "rec_stop" and msg.get("discard") is True:
                            discard_seen.set()
                except Exception:
                    pass

            peer_th = threading.Thread(target=_peer, daemon=True)
            peer_th.start()
            try:
                with self.assertRaises(OperationCancelled) as cm:
                    plat.start_recording(tmp / "rt", seq_id=33, cancel_token=tok)
                self.assertEqual(cm.exception.reason, "late_ok_cancel")
                self.assertFalse(plat.is_recording)
                self.assertTrue(discard_seen.wait(timeout=2.0), f"expected discard frame, got {frames}")
            finally:
                writer.close(send_quit=False)
                plat.close()
                proc.close_all()
                reader.join(timeout=3.0)
                peer_th.join(timeout=3.0)

    def test_wsl_cancel_and_stale_ok_discard_write_failure_reaps_original_writer(self) -> None:
        # 1. Cancel after rec_start sent when discard write returns "not_sent" -> must reap original writer1
        #    while leaving a newer swapped-in writer2 untouched.
        with tempfile.TemporaryDirectory(prefix="avi-wsl-reap-c-") as td:
            tmp = Path(td)
            plat = WslPlatform(Config(audio=AudioConfig(wsl_source="wasapi")), env={"HOME": str(tmp)})
            plat._use_winmm = True
            proc1, writer1, reader1 = self._attach_fake_shim(plat)
            proc2 = _FakePipeShimProc()
            writer2 = _ShimWriter(proc2)  # type: ignore[arg-type]

            rec_start_seen = threading.Event()

            def _read_w1() -> None:
                try:
                    for raw in proc1.peer_in:
                        msg = json.loads(raw)
                        if msg.get("cmd") == "rec_start":
                            rec_start_seen.set()
                except Exception:
                    pass

            peer_th = threading.Thread(target=_read_w1, daemon=True)
            peer_th.start()

            tok = CancelToken()
            outcome: dict[str, Any] = {}
            write_calls: list[tuple[dict[str, Any], Any, float]] = []
            reaped_writers: list[Any] = []
            orig_reap = plat._reap_unowned_writer

            def _fake_write_cmd(
                payload: dict[str, Any], *, writer: Any = None, timeout_sec: float = 0.25
            ) -> str:
                write_calls.append((dict(payload), writer, float(timeout_sec)))
                return "not_sent"

            def _spy_reap(w: Any) -> None:
                reaped_writers.append(w)
                orig_reap(w)

            def _run() -> None:
                try:
                    plat.start_recording(tmp / "rt", seq_id=41, cancel_token=tok)
                except BaseException as exc:
                    outcome["exc"] = exc

            try:
                with (
                    mock.patch.object(plat, "_write_shim_command", side_effect=_fake_write_cmd),
                    mock.patch.object(plat, "_reap_unowned_writer", side_effect=_spy_reap),
                ):
                    th = threading.Thread(target=_run, daemon=True)
                    th.start()
                    self.assertTrue(rec_start_seen.wait(timeout=2.0))
                    with plat._shim_lock:
                        plat._shim = proc2  # type: ignore[assignment]
                        plat._shim_writer = writer2
                    self.assertTrue(tok.cancel("user_cancel"))
                    th.join(timeout=2.0)
                    self.assertFalse(th.is_alive())

                self.assertIsInstance(outcome.get("exc"), OperationCancelled)
                self.assertEqual(len(write_calls), 1)
                req_sent, target_w, to_sec = write_calls[0]
                self.assertEqual(req_sent.get("cmd"), "rec_stop")
                self.assertIs(req_sent.get("discard"), True)
                self.assertIs(target_w, writer1)
                self.assertAlmostEqual(to_sec, 0.25, places=3)
                self.assertEqual(reaped_writers, [writer1])
                self.assertIsNotNone(proc1.poll(), "original proc1 must be killed/reaped on discard write failure")
                self.assertIsNone(proc2.poll(), "newer proc2 must remain untouched")
            finally:
                writer1.close(send_quit=False)
                writer2.close(send_quit=False)
                plat.close()
                proc1.close_all()
                proc2.close_all()
                reader1.join(timeout=3.0)
                peer_th.join(timeout=3.0)

        # 2. Non-cancelled stale_ok (generation advanced concurrently before rec_start ok=True returned)
        #    also checks discard receipt and reaps original writer when receipt != "sent".
        with tempfile.TemporaryDirectory(prefix="avi-wsl-reap-stale-") as td:
            tmp = Path(td)
            plat = WslPlatform(Config(audio=AudioConfig(wsl_source="wasapi")), env={"HOME": str(tmp)})
            plat._use_winmm = True
            proc1, writer1, reader1 = self._attach_fake_shim(plat)
            write_calls2: list[tuple[dict[str, Any], Any, float]] = []
            reaped_writers2: list[Any] = []
            orig_reap2 = plat._reap_unowned_writer

            def _peer_bump_and_reply() -> None:
                try:
                    for raw in proc1.peer_in:
                        msg = json.loads(raw)
                        if msg.get("cmd") == "rec_start":
                            with plat._winmm_state_lock:
                                plat._winmm_gen += 1
                                plat._rec_writer = None
                            reply = {"type": "reply", "reply": "rec_start", "seq_id": msg["seq_id"], "ok": True}
                            proc1.peer_out.write(json.dumps(reply) + "\n")
                            proc1.peer_out.flush()
                except Exception:
                    pass

            peer_th2 = threading.Thread(target=_peer_bump_and_reply, daemon=True)
            peer_th2.start()

            def _fake_write_cmd2(
                payload: dict[str, Any], *, writer: Any = None, timeout_sec: float = 0.25
            ) -> str:
                write_calls2.append((dict(payload), writer, float(timeout_sec)))
                return "not_sent"

            def _spy_reap2(w: Any) -> None:
                reaped_writers2.append(w)
                orig_reap2(w)

            try:
                with (
                    mock.patch.object(plat, "_write_shim_command", side_effect=_fake_write_cmd2),
                    mock.patch.object(plat, "_reap_unowned_writer", side_effect=_spy_reap2),
                ):
                    with self.assertRaises(MicrophoneUnavailableError):
                        plat.start_recording(tmp / "rt", seq_id=42)

                self.assertEqual(len(write_calls2), 1)
                self.assertEqual(write_calls2[0][0].get("cmd"), "rec_stop")
                self.assertIs(write_calls2[0][0].get("discard"), True)
                self.assertIs(write_calls2[0][1], writer1)
                self.assertAlmostEqual(write_calls2[0][2], 0.25, places=3)
                self.assertEqual(reaped_writers2, [writer1])
                self.assertIsNotNone(proc1.poll(), "stale_ok discard failure must reap unowned writer1")
            finally:
                writer1.close(send_quit=False)
                plat.close()
                proc1.close_all()
                reader1.join(timeout=3.0)
                peer_th2.join(timeout=3.0)

    def test_win_shim_bridge_uses_async_wasapi_startup_and_stays_pure_ascii(self) -> None:
        pkg_dir = Path(__file__).resolve().parents[1] / "src" / "agent_voice_input"
        ps1_path = pkg_dir / "win_shim.ps1"
        cs_paths = sorted((pkg_dir / "win_shim").glob("*.cs"))
        self.assertTrue(cs_paths)
        for p in [ps1_path, *cs_paths]:
            raw = p.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {p}")
            self.assertTrue(all(b <= 0x7F for b in raw), f"non-ASCII byte found in {p}")

        ps1_text = ps1_path.read_text(encoding="ascii")
        bridge_loop = ps1_text.split(":bridgeLoop while", 1)[1]
        self.assertNotIn("[VoiceWinShim]::StartRecording(", bridge_loop)
        self.assertIn("[VoiceWinShim]::BeginStartRecording(", bridge_loop)
        self.assertIn("[VoiceWinShim]::TryCompletePendingStart(", ps1_text)
        self.assertIn("Complete-PendingRecStart", bridge_loop)
        self.assertIn("[VoiceWinShim]::AbortPendingStartIfMatching(", bridge_loop)

        bridge_cs = (pkg_dir / "win_shim" / "NativeBridge.cs").read_text(encoding="ascii")
        self.assertIn("HasPendingRecStartUpdate()", bridge_cs)
        self.assertIn("DisposeRecStartWatchdog();", bridge_cs)

    def test_wsl_pulse_cancel_during_first_frame_wait_aborts_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-wsl-pulse-") as td:
            tmp = Path(td)
            pid_file = tmp / "wsl_pulse.pid"
            plat = WslPlatform(Config(audio=AudioConfig(wsl_source="pulse")), env={"HOME": str(tmp)})
            plat._use_winmm = False
            plat._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: _hanging_child_cmd(pid_file))

            seen_timeouts: list[float] = []
            orig_start = FfmpegWavRecorder.start

            def _spy_start(rec_self: FfmpegWavRecorder, *a: Any, **kw: Any) -> None:
                seen_timeouts.append(float(kw.get("startup_timeout_sec", 0.0)))
                return orig_start(rec_self, *a, **kw)

            tok = CancelToken()
            outcome: dict[str, Any] = {}

            def _run() -> None:
                try:
                    plat.start_recording(tmp / "rt", seq_id=22, cancel_token=tok)
                except BaseException as exc:
                    outcome["exc"] = exc
                outcome["elapsed"] = time.monotonic() - outcome.get("cancel_ts", time.monotonic())

            try:
                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_start):
                    th = threading.Thread(target=_run, daemon=True)
                    th.start()
                    child_pid = _wait_for_pid_file(pid_file)
                    outcome["cancel_ts"] = time.monotonic()
                    self.assertTrue(tok.cancel("pulse_cancel"))
                    th.join(timeout=3.0)
                    self.assertFalse(th.is_alive())
                self.assertEqual(seen_timeouts, [WSL_PULSE_FFMPEG_STARTUP_TIMEOUT_SEC])
                self.assertIsInstance(outcome.get("exc"), OperationCancelled)
                self.assertEqual(outcome["exc"].reason, "pulse_cancel")
                self.assertLess(outcome["elapsed"], 2.0)
                self.assertFalse(plat.is_recording)
                self.assertEqual(plat._rec_mode, "")
                _assert_pid_dead(self, child_pid)
            finally:
                plat.close()


class TestLinuxCancellableStartRecording(unittest.TestCase):
    def _make_linux_platform(self, tmp: Path, cmd_factory: Any) -> LinuxPlatform:
        env = {"HOME": str(tmp), "WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": str(tmp)}
        (tmp / "wayland-0").touch()
        plat = LinuxPlatform(Config(audio=AudioConfig(tail_drain_sec=0.0)), env=env)
        plat._ff_rec = FfmpegWavRecorder(cmd_factory=cmd_factory)
        plat._resolve_effective_audio_source = lambda loopback=False, force_sync=False: (  # type: ignore[method-assign]
            "alsa_input.pci-0000_00_1f.3.analog-stereo",
            False,
            True,
        )
        return plat

    def test_linux_cancel_during_first_frame_wait_aborts_ffmpeg_and_clears_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-lin-c1-") as td:
            tmp = Path(td)
            pid_file = tmp / "linux_ff.pid"
            plat = self._make_linux_platform(tmp, lambda _f, _s: _hanging_child_cmd(pid_file))
            seen_timeouts: list[float] = []
            orig_start = FfmpegWavRecorder.start

            def _spy_start(rec_self: FfmpegWavRecorder, *a: Any, **kw: Any) -> None:
                seen_timeouts.append(float(kw.get("startup_timeout_sec", 0.0)))
                return orig_start(rec_self, *a, **kw)

            tok = CancelToken()
            outcome: dict[str, Any] = {}

            def _run() -> None:
                try:
                    plat.start_recording(tmp / "rt", seq_id=31, cancel_token=tok)
                except BaseException as exc:
                    outcome["exc"] = exc
                outcome["elapsed"] = time.monotonic() - outcome.get("cancel_ts", time.monotonic())

            try:
                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_start):
                    th = threading.Thread(target=_run, daemon=True)
                    th.start()
                    child_pid = _wait_for_pid_file(pid_file)
                    outcome["cancel_ts"] = time.monotonic()
                    self.assertTrue(tok.cancel("user_cancel"))
                    th.join(timeout=3.0)
                    self.assertFalse(th.is_alive())
                self.assertEqual(seen_timeouts, [6.0])
                self.assertIsInstance(outcome.get("exc"), OperationCancelled)
                self.assertEqual(outcome["exc"].reason, "user_cancel")
                self.assertLess(outcome["elapsed"], 2.0)
                self.assertFalse(plat.is_recording)
                self.assertIsNone(plat._active_rec)
                self.assertIsNone(plat._spawning_rec)
                _assert_pid_dead(self, child_pid)
            finally:
                plat.close()

    def test_linux_cancel_pre_cancelled_post_race_and_legacy_abort_compat(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-lin-c2-") as td:
            tmp = Path(td)
            pid_file = tmp / "linux_post.pid"
            spawns = 0

            def _factory(_f: str, _s: str) -> list[str]:
                nonlocal spawns
                spawns += 1
                return _pcm_then_sleep_cmd(pid_file)

            plat = self._make_linux_platform(tmp, _factory)
            try:
                # 1. Pre-cancelled short-circuits before spawning FFmpeg.
                pre_tok = CancelToken()
                pre_tok.cancel("pre_cancel")
                with self.assertRaises(OperationCancelled) as cm_pre:
                    plat.start_recording(tmp / "rt", seq_id=1, cancel_token=pre_tok)
                self.assertEqual(cm_pre.exception.reason, "pre_cancel")
                self.assertEqual(spawns, 0)

                # 2. Post-first-frame cancel race right before _active_rec commit.
                post_tok = CancelToken()
                orig_start = FfmpegWavRecorder.start

                def _cancel_after_start(rec_self: FfmpegWavRecorder, *a: Any, **kw: Any) -> None:
                    orig_start(rec_self, *a, **kw)
                    post_tok.cancel("post_race")

                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_cancel_after_start):
                    with self.assertRaises(OperationCancelled) as cm_post:
                        plat.start_recording(tmp / "rt", seq_id=2, cancel_token=post_tok)
                self.assertEqual(cm_post.exception.reason, "post_race")
                child_pid = _wait_for_pid_file(pid_file)
                _assert_pid_dead(self, child_pid)
                self.assertFalse(plat.is_recording)
                self.assertIsNone(plat._active_rec)

                # 3. Legacy arm/abort/disarm hooks removed in Phase 2B (CancelToken is single startup cancel path).
                self.assertFalse(hasattr(plat, "arm_recording_startup"))
                self.assertFalse(hasattr(plat, "abort_recording_startup"))
                self.assertFalse(hasattr(plat, "disarm_recording_startup"))
            finally:
                plat.close()


if __name__ == "__main__":
    unittest.main()
