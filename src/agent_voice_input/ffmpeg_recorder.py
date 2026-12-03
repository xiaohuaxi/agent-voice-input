"""FFmpeg streaming WAV recorder, startup error classification, and key-test helper."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Mapping

from .audio_proc import pack_pcm16_mono_wav, resolve_ffmpeg_bin
from .hud import pcm16le_rms_level
from .platform_common import MicrophoneUnavailableError, NoMicrophoneError


def classify_ffmpeg_startup_error(
    stderr: str,
    rc: int | None,
    *,
    diagnostic: str,
    has_known_input: bool | None = None,
) -> NoMicrophoneError | MicrophoneUnavailableError:
    low = (stderr or "").lower()
    if any(
        tok in low
        for tok in (
            "permission denied",
            "not authorized",
            "access denied",
            "operation not permitted",
            "authorization",
        )
    ):
        return MicrophoneUnavailableError(
            f"microphone access denied ({diagnostic})",
            reason_code="mic_permission",
            hud_state="mic_permission",
        )
    if any(
        tok in low
        for tok in (
            "device or resource busy",
            "resource busy",
            "device in use",
            "is busy",
            "startup_timeout_no_frames",
        )
    ):
        return MicrophoneUnavailableError(
            f"microphone busy ({diagnostic})",
            reason_code="mic_unavailable",
            hud_state="mic_unavailable",
        )
    if any(
        tok in low
        for tok in (
            "device not found",
            "no such device",
            "no such entity",
            "cannot find audio device",
            "unknown input",
        )
    ):
        return NoMicrophoneError(f"no microphone input device available ({diagnostic})")
    if has_known_input is True:
        return MicrophoneUnavailableError(
            f"microphone temporarily unavailable ({diagnostic})",
            reason_code="mic_unavailable",
            hud_state="mic_unavailable",
        )
    return NoMicrophoneError(f"no microphone input device available ({diagnostic})")


class FfmpegWavRecorder:
    def __init__(self, cmd_factory: Callable[[str, str], list[str]] | None = None) -> None:
        self._cmd_factory = cmd_factory
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._err_reader: threading.Thread | None = None
        self._wd_stop_evt: threading.Event | None = None
        self._wd_thread: threading.Thread | None = None
        self._startup_evt: threading.Event | None = None
        self._aborted = threading.Event()
        self._force_kill = False
        self._buf = bytearray()
        self._err_buf = bytearray()
        self._stdout_eof = False
        self._stopping = False
        self._stall_triggered = False
        self._last_chunk_ts: float = 0.0
        self._unexpected_exit_cb: Callable[[], None] | None = None
        self._level_cb: Callable[[float], None] | None = None
        self._live_level: float = 0.0
        self._live_level_ts: float = 0.0
        self.first_chunk_ts: float = 0.0
        self.last_chunk_ts: float = 0.0
        self.last_stderr: str = ""
        self.last_returncode: int | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return (
                self._proc is not None
                and not self._stopping
                and not self._stdout_eof
                and self._proc.poll() is None
            )

    @property
    def current_level(self) -> float:
        if self._proc is None or (time.monotonic() - self._live_level_ts) > 0.25:
            return 0.0
        return self._live_level

    def _build_cmd(self, fmt: str, source: str) -> list[str]:
        if self._cmd_factory is not None:
            return self._cmd_factory(fmt, source)
        in_opts = ["-sample_rate", "16000", "-channels", "1", "-fragment_size", "640"] if fmt == "pulse" else []
        return [resolve_ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error", "-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer", "-flags", "low_delay", *in_opts, "-f", fmt, "-i", source, "-ac", "1", "-ar", "16000", "-f", "s16le", "-acodec", "pcm_s16le", "-flush_packets", "1", "pipe:1"]

    def _read_pipe(self, pipe: Any, sink: bytearray, limit: int = 0) -> None:
        read_fn = (getattr(pipe, "read1", None) or pipe.read) if not limit else pipe.read
        chunk_sz = 2048 if not limit else 4096
        try:
            while chunk := read_fn(chunk_sz):
                sink.extend(chunk)
                if limit:
                    if len(sink) > limit:
                        del sink[:-limit]
                elif self._buf is sink:
                    self._live_level = pcm16le_rms_level(chunk)
                    self._live_level_ts = time.monotonic()
        except Exception:
            pass
        finally:
            try: pipe.close()
            except Exception: pass

    def _read_stdout(
        self,
        pipe: Any,
        sink: bytearray,
        startup_evt: threading.Event,
        proc: subprocess.Popen[bytes],
        err_reader: threading.Thread,
        err_buf: bytearray,
    ) -> None:
        read_fn = getattr(pipe, "read1", None) or pipe.read
        try:
            while chunk := read_fn(1600):
                now_ts = time.monotonic()
                sink.extend(chunk)
                self._last_chunk_ts = now_ts
                self.last_chunk_ts = now_ts
                if len(sink) >= 2 and not startup_evt.is_set():
                    self.first_chunk_ts = now_ts
                    startup_evt.set()
                lvl = pcm16le_rms_level(chunk)
                self._live_level = lvl
                self._live_level_ts = now_ts
                if (lvl_cb := self._level_cb) is not None:
                    try:
                        lvl_cb(lvl)
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try: pipe.close()
            except Exception: pass
            startup_evt.set()
            cb: Callable[[], None] | None = None
            with self._lock:
                if self._proc is proc:
                    self._stdout_eof = True
                still_active = (
                    self._proc is proc
                    and not self._stopping
                    and self._unexpected_exit_cb is not None
                )
            if still_active:
                try:
                    rc = proc.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    rc = proc.poll()
                err_reader.join(timeout=0.15)
                with self._lock:
                    if self._proc is proc and not self._stopping:
                        self.last_returncode = rc
                        raw_err = bytes(err_buf).decode("utf-8", errors="replace").strip()
                        if self._stall_triggered:
                            raw_err = f"{raw_err} [stream_stalled]".strip()
                        elif rc == 0 and not raw_err:
                            raw_err = "unexpected_eof_rc0"
                        self.last_stderr = raw_err
                        cb = self._unexpected_exit_cb
                        self._unexpected_exit_cb = None
                        if (wd_evt := self._wd_stop_evt) is not None:
                            wd_evt.set()
            if cb is not None:
                threading.Thread(target=cb, daemon=True).start()

    def _watch_stall(
        self,
        proc: subprocess.Popen[bytes],
        sink: bytearray,
        wd_stop_evt: threading.Event,
        start_ts: float,
        stall_timeout_sec: float,
    ) -> None:
        initial_grace_sec = max(1.6, stall_timeout_sec * 1.5)
        poll_sec = max(0.04, min(0.12, stall_timeout_sec / 4.0))
        while not wd_stop_evt.wait(poll_sec):
            with self._lock:
                if self._proc is not proc or self._stopping or self._stdout_eof:
                    return
                last_ts = self._last_chunk_ts
                got_audio = len(sink) >= 2
            now = time.monotonic()
            stalled = (
                (now - last_ts) >= stall_timeout_sec
                if (got_audio and last_ts > 0.0)
                else (now - start_ts) >= initial_grace_sec
            )
            if stalled:
                with self._lock:
                    if self._proc is not proc or self._stopping:
                        return
                    self._stall_triggered = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                return

    def reset_abort(self) -> None:
        """Clear abort latch before reusing a recorder instance sequentially."""
        self._force_kill = False
        self._aborted.clear()

    def abort(self) -> None:
        """Wake any startup or tail-drain wait and force-kill an active subprocess."""
        self._force_kill = True
        self._aborted.set()
        with self._lock:
            startup_evt = self._startup_evt
            proc = self._proc
        if startup_evt is not None:
            startup_evt.set()
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    def start(
        self,
        fmt: str,
        source: str,
        runtime_dir: Path | None = None,
        env: Mapping[str, str] | None = None,
        *,
        verify_startup: bool = False,
        startup_timeout_sec: float = 6.0,
        stall_timeout_sec: float = 1.2,
        has_known_input: bool | None = None,
        on_unexpected_exit: Callable[[], None] | None = None,
        on_level: Callable[[float], None] | None = None,
    ) -> None:
        if self._aborted.is_set():
            raise MicrophoneUnavailableError(
                "microphone recording aborted",
                reason_code="mic_unavailable",
                hud_state="mic_unavailable",
            )
        if self._proc is not None:
            self._stop_impl(drain_sec=0.0)
        cmd = self._build_cmd(fmt, source)
        if self._aborted.is_set():
            raise MicrophoneUnavailableError(
                "microphone recording aborted",
                reason_code="mic_unavailable",
                hud_state="mic_unavailable",
            )
        buf, err_buf = bytearray(), bytearray()
        startup_evt = threading.Event()
        start_ts = time.monotonic()
        self.last_stderr, self.last_returncode, self.first_chunk_ts, self.last_chunk_ts = "", None, 0.0, 0.0

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            env=dict(os.environ if env is None else env),
        )
        err_reader: threading.Thread | None = None
        reader: threading.Thread | None = None
        wd_evt: threading.Event | None = None
        wd_thr: threading.Thread | None = None
        try:
            assert proc.stdout is not None and proc.stderr is not None
            err_reader = threading.Thread(target=self._read_pipe, args=(proc.stderr, err_buf, 512), daemon=True)
            reader = threading.Thread(
                target=self._read_stdout,
                args=(proc.stdout, buf, startup_evt, proc, err_reader, err_buf),
                daemon=True,
            )
            with self._lock:
                if self._aborted.is_set():
                    raise MicrophoneUnavailableError(
                        "microphone recording aborted",
                        reason_code="mic_unavailable",
                        hud_state="mic_unavailable",
                    )
                self._proc, self._reader, self._err_reader, self._buf, self._err_buf = (
                    proc,
                    reader,
                    err_reader,
                    buf,
                    err_buf,
                )
                self._wd_stop_evt, self._wd_thread = None, None
                self._startup_evt = startup_evt
                self._stdout_eof = False
                self._stopping = False
                self._stall_triggered = False
                self._last_chunk_ts = 0.0
                self._unexpected_exit_cb = None
                self._level_cb = on_level
                self._live_level, self._live_level_ts = 0.0, 0.0
            err_reader.start()
            reader.start()

            if verify_startup:
                deadline = time.monotonic() + max(0.02, float(startup_timeout_sec))
                while not startup_evt.is_set():
                    if self._aborted.is_set():
                        raise MicrophoneUnavailableError(
                            "microphone recording aborted",
                            reason_code="mic_unavailable",
                            hud_state="mic_unavailable",
                        )
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    startup_evt.wait(timeout=min(0.03, rem))
                if self._aborted.is_set():
                    raise MicrophoneUnavailableError(
                        "microphone recording aborted",
                        reason_code="mic_unavailable",
                        hud_state="mic_unavailable",
                    )
                with self._lock:
                    saw_eof = self._stdout_eof
                if len(buf) < 2:
                    exited = saw_eof or proc.poll() is not None
                    if exited:
                        try:
                            rc = proc.wait(timeout=0.25)
                        except subprocess.TimeoutExpired:
                            rc = proc.poll()
                        err_reader.join(timeout=0.15)
                    else:
                        rc = None
                    err_txt = bytes(err_buf).decode("utf-8", errors="replace").strip()
                    self._stop_impl(drain_sec=0.0)
                    if exited:
                        self.last_returncode = rc
                        self.last_stderr = err_txt or ("startup_eof_rc0" if rc == 0 else "")
                    else:
                        self.last_returncode = None
                        self.last_stderr = err_txt or "startup_timeout_no_frames"
                    raise classify_ffmpeg_startup_error(
                        self.last_stderr,
                        rc,
                        diagnostic=self.diagnostic_summary(),
                        has_known_input=has_known_input,
                    )

            if on_unexpected_exit is not None:
                early_eof = False
                with self._lock:
                    if self._aborted.is_set():
                        raise MicrophoneUnavailableError(
                            "microphone recording aborted",
                            reason_code="mic_unavailable",
                            hud_state="mic_unavailable",
                        )
                    if self._proc is proc and not self._stopping:
                        if self._stdout_eof or proc.poll() is not None:
                            early_eof = True
                        else:
                            self._unexpected_exit_cb = on_unexpected_exit
                            if stall_timeout_sec > 0.0:
                                wd_evt = threading.Event()
                                wd_thr = threading.Thread(
                                    target=self._watch_stall,
                                    args=(proc, buf, wd_evt, start_ts, float(stall_timeout_sec)),
                                    daemon=True,
                                )
                                self._wd_stop_evt = wd_evt
                                self._wd_thread = wd_thr
                if wd_thr is not None:
                    wd_thr.start()
                if early_eof:
                    try:
                        rc = proc.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        rc = proc.poll()
                    err_reader.join(timeout=0.15)
                    should_fire = False
                    with self._lock:
                        if self._proc is proc and not self._stopping:
                            self.last_returncode = rc
                            raw_err = bytes(err_buf).decode("utf-8", errors="replace").strip()
                            self.last_stderr = raw_err or ("unexpected_eof_rc0" if rc == 0 else "")
                            should_fire = True
                    if should_fire:
                        threading.Thread(target=on_unexpected_exit, daemon=True).start()

            with self._lock:
                if self._startup_evt is startup_evt:
                    self._startup_evt = None
                if self._aborted.is_set():
                    raise MicrophoneUnavailableError(
                        "microphone recording aborted",
                        reason_code="mic_unavailable",
                        hud_state="mic_unavailable",
                    )
        except BaseException:
            with self._lock:
                if self._startup_evt is startup_evt:
                    self._startup_evt = None
                if self._proc is proc:
                    self._proc, self._reader, self._err_reader, self._buf, self._err_buf = (
                        None,
                        None,
                        None,
                        bytearray(),
                        bytearray(),
                    )
                    self._wd_stop_evt, self._wd_thread = None, None
                    self._stdout_eof = False
                    self._stopping = True
                    self._stall_triggered = False
                    self._last_chunk_ts = 0.0
                    self._unexpected_exit_cb = None
                    self._level_cb = None
                    self._live_level, self._live_level_ts = 0.0, 0.0
            if wd_evt is not None:
                wd_evt.set()
            if wd_thr is not None and wd_thr.ident is not None and wd_thr is not threading.current_thread():
                wd_thr.join(timeout=0.5)
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            if reader is not None and reader.ident is not None and reader is not threading.current_thread():
                reader.join(timeout=1.0)
            if err_reader is not None and err_reader.ident is not None and err_reader is not threading.current_thread():
                err_reader.join(timeout=1.0)
            for pipe, thr in ((proc.stdout, reader), (proc.stderr, err_reader)):
                if pipe is not None and (thr is None or not thr.is_alive()):
                    try:
                        pipe.close()
                    except Exception:
                        pass
            raise

    def stop(self, *, drain_sec: float = 0.0) -> bytes:
        if drain_sec <= 0.0:
            self._aborted.set()
        return self._stop_impl(drain_sec=drain_sec)

    def _stop_impl(self, *, drain_sec: float = 0.0) -> bytes:
        with self._lock:
            proc, reader, err_reader, buf, err_buf = self._proc, self._reader, self._err_reader, self._buf, self._err_buf
            wd_evt, wd_thr = self._wd_stop_evt, self._wd_thread
            startup_evt = self._startup_evt
            self._proc, self._reader, self._err_reader, self._buf, self._err_buf = None, None, None, bytearray(), bytearray()
            self._wd_stop_evt, self._wd_thread = None, None
            self._startup_evt = None
            self._stopping = True
            self._stdout_eof = False
            self._unexpected_exit_cb = None
            self._level_cb = None
            self._live_level, self._live_level_ts = 0.0, 0.0
        if startup_evt is not None:
            startup_evt.set()
        if wd_evt is not None:
            wd_evt.set()
        if wd_thr is not None and wd_thr.ident is not None and wd_thr is not threading.current_thread():
            wd_thr.join(timeout=0.5)
        if proc is None:
            return b""
        aborted_during_drain = False
        if drain_sec > 0.0 and proc.poll() is None:
            aborted_during_drain = self._aborted.wait(timeout=drain_sec)
        sig_plan = (
            ((signal.SIGKILL, 1.0),)
            if (self._force_kill or aborted_during_drain)
            else ((signal.SIGTERM, 0.18), (signal.SIGKILL, 1.0))
        )
        for sig, wait_s in sig_plan:
            if proc.poll() is not None:
                break
            try: os.killpg(proc.pid, sig)
            except ProcessLookupError: pass
            except OSError:
                try: proc.send_signal(sig)
                except ProcessLookupError: pass
            try: proc.wait(timeout=wait_s); break
            except subprocess.TimeoutExpired: continue
        if reader is not None and reader.ident is not None and reader is not threading.current_thread():
            # Lock-safety invariant: join() must keep a finite timeout so stop_recording() held
            # under capture_lane never deadlocks with an exit callback enqueuing to capture_lane.
            reader.join(timeout=1.0)
        if err_reader is not None and err_reader.ident is not None and err_reader is not threading.current_thread():
            err_reader.join(timeout=1.0)
        self._live_level, self._live_level_ts = 0.0, 0.0
        self.last_returncode = proc.returncode
        self.last_stderr = bytes(err_buf).decode("utf-8", errors="replace").strip()
        raw = bytes(buf)
        even_n = len(raw) - (len(raw) % 2)
        return pack_pcm16_mono_wav(raw[:even_n]) if even_n >= 2 else b""

    def diagnostic_summary(self) -> str:
        parts = [f"rc={self.last_returncode}"] if self.last_returncode is not None else []
        if self.last_stderr:
            parts.append("stderr=" + " ".join(self.last_stderr.splitlines())[-240:])
        return f"ffmpeg_empty({', '.join(parts)})" if parts else "ffmpeg_empty"


def stream_key_test_proc(cmd: list[str], *, env: Mapping[str, str] | None = None) -> int:
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        env=None if env is None else dict(env),
    )
    try:
        assert proc.stdout is not None
        for ln in iter(proc.stdout.readline, ""):
            if ln.strip():
                print(ln.strip(), flush=True)
        return proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.terminate()

