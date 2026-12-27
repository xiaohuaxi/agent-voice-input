"""16 kHz mono WAV decoding, -50 dBFS silence gating, and -20 dBFS RMS normalization.

Pure Python 3.10+ standard library implementation (zero third-party dependencies).
"""
from __future__ import annotations

import array
import contextlib
from dataclasses import dataclass
import datetime
import io
import json
import math
import operator
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
import wave

from . import __version__
from . import _os_compat
from ._vendor.py_zerokit import file_lock as _zerokit_file_lock
from .cancel import CancelToken, OperationCancelled, combine_cancel_check as _combine_cancel_check
from .config import (
    UTTERANCE_ID_RE,
    AudioConfig,
    ensure_app_dir,
    ensure_secure_dir,
    format_local_iso_ts,
    generate_utterance_id,
    is_hermetic_env,
    parse_diag_ts,
)

TARGET_SAMPLE_RATE = 16000
TARGET_CHANNELS = 1
TARGET_SAMPLE_WIDTH = 2  # 16-bit signed little-endian PCM
PEAK_LIMIT_RATIO = 0.99
PEAK_LIMIT_INT16 = int(round(PEAK_LIMIT_RATIO * 32767))  # 32440

DEFAULT_MAX_CHUNK_SEC = 180.0
SINGLE_HOP_MAX_CHUNK_SEC = 610.0
SINGLE_HOP_MP3_MIN_WAV_BYTES = 96_000
DEFAULT_SEARCH_WINDOW_SEC = 45.0
_SPLIT_FRAME_SAMPLES = 320  # 20 ms @ 16 kHz (50 fps)

FAILED_AUDIO_MAX_FILES = 10
FAILED_AUDIO_MAX_AGE_SEC = 24 * 3600.0
_FAILED_LABEL_CLEAN_RE = re.compile(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+")


class AudioError(RuntimeError):
    """Raised when audio decoding or ffmpeg conversion fails."""

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AudioGateResult:
    passed: bool
    reason: str  # "ok" | "too_short" | "silence"
    wav_bytes: bytes
    duration_sec: float
    voiced_sec: float
    rms_dbfs: float
    gain_db: float
    all_zero: bool = False
    trimmed_sec: float = 0.0
    trim_cuts: int = 0
    steady_noise_gated: bool = False


_STEADY_NOISE_MIN_DURATION_SEC = 3.0
_STEADY_NOISE_MAX_CREST_DB = 9.0
_STEADY_NOISE_MAX_DYNAMIC_RANGE_DB = 6.5
_STEADY_NOISE_MAX_PEAK_HEADROOM_DB = 7.5
_STEADY_NOISE_BURST_FRAMES = 15  # 0.30 s @ 50 fps
_STEADY_NOISE_BURST_MARGIN_DB = 6.0
_STEADY_NOISE_MIN_ZCR = 0.32


_TRIM_MIN_INPUT_SAMPLES = 4 * TARGET_SAMPLE_RATE
_TRIM_MIN_SAVING_SAMPLES = 1 * TARGET_SAMPLE_RATE
_TRIM_EDGE_MARGIN_SAMPLES = int(round(0.20 * TARGET_SAMPLE_RATE))
_TRIM_BRIDGE_SIDE_FRAMES = 15  # 0.30 s @ 50 fps
_TRIM_CROSSFADE_SAMPLES = int(round(0.010 * TARGET_SAMPLE_RATE))  # 10 ms


@dataclass(frozen=True)
class _TrimPreset:
    min_pause_samples: int
    keep_after_samples: int
    keep_before_samples: int
    lead_keep_samples: int
    trail_keep_samples: int
    max_bridge_frames: int


_TRIM_PRESETS: dict[str, _TrimPreset] = {
    "balanced": _TrimPreset(
        min_pause_samples=int(round(1.20 * TARGET_SAMPLE_RATE)),
        keep_after_samples=int(round(0.35 * TARGET_SAMPLE_RATE)),
        keep_before_samples=int(round(0.25 * TARGET_SAMPLE_RATE)),
        lead_keep_samples=int(round(0.30 * TARGET_SAMPLE_RATE)),
        trail_keep_samples=int(round(0.45 * TARGET_SAMPLE_RATE)),
        max_bridge_frames=3,
    ),
    "conservative": _TrimPreset(
        min_pause_samples=int(round(1.60 * TARGET_SAMPLE_RATE)),
        keep_after_samples=int(round(0.45 * TARGET_SAMPLE_RATE)),
        keep_before_samples=int(round(0.35 * TARGET_SAMPLE_RATE)),
        lead_keep_samples=int(round(0.40 * TARGET_SAMPLE_RATE)),
        trail_keep_samples=int(round(0.55 * TARGET_SAMPLE_RATE)),
        max_bridge_frames=2,
    ),
}


def _compute_frame_db(samples: Sequence[int]) -> list[float]:
    """Compute 20 ms frame RMS levels in dBFS for 16 kHz mono int16 PCM."""
    fs = _SPLIT_FRAME_SAMPLES
    inv_full_scale_sq = 1.0 / (32768.0 * 32768.0)
    mul = operator.mul
    log10 = math.log10
    frame_db: list[float] = []
    for off in range(0, len(samples), fs):
        blk = samples[off : off + fs]
        msq = sum(map(mul, blk, blk)) * inv_full_scale_sq / len(blk)
        frame_db.append(10.0 * log10(msq) if msq > 1e-12 else -120.0)
    return frame_db


def _is_steady_noise_pcm(
    samples: Sequence[int],
    *,
    duration_sec: float,
    eff_floor: float,
    rms_dbfs: float,
    voiced: Sequence[int],
) -> bool:
    """Detect flat broadband steady noise on unscaled raw PCM before trimming/gain."""
    if duration_sec < _STEADY_NOISE_MIN_DURATION_SEC or not voiced:
        return False
    peak_abs = max(abs(max(voiced)), abs(min(voiced)))
    peak_db = 20.0 * math.log10(max(peak_abs / 32768.0, 1e-10))
    # Coarse filter: speech has > 9 dB crest factor, skipping per-frame work on normal dictation.
    if (peak_db - rms_dbfs) > _STEADY_NOISE_MAX_CREST_DB:
        return False

    frame_db = _compute_frame_db(samples)
    voiced_indices = [idx for idx, db in enumerate(frame_db) if db > eff_floor]
    if not voiced_indices:
        return False
    sorted_v = sorted(frame_db[idx] for idx in voiced_indices)
    nv = len(sorted_v)
    vp10 = sorted_v[int(0.10 * (nv - 1))]
    vp50 = sorted_v[int(0.50 * (nv - 1))]
    vp95 = sorted_v[int(0.95 * (nv - 1))]

    if (vp95 - vp10) > _STEADY_NOISE_MAX_DYNAMIC_RANGE_DB:
        return False
    if (peak_db - vp95) > _STEADY_NOISE_MAX_PEAK_HEADROOM_DB:
        return False

    burst_w = _STEADY_NOISE_BURST_FRAMES
    if len(frame_db) >= burst_w:
        burst_sum_thr = (vp50 + _STEADY_NOISE_BURST_MARGIN_DB) * burst_w
        cur_sum = sum(frame_db[:burst_w])
        if cur_sum > burst_sum_thr:
            return False
        for idx in range(burst_w, len(frame_db)):
            cur_sum += frame_db[idx] - frame_db[idx - burst_w]
            if cur_sum > burst_sum_thr:
                return False

    fs = _SPLIT_FRAME_SAMPLES
    zcr_sum = 0.0
    zcr_frames = 0
    for idx in voiced_indices:
        blk = samples[idx * fs : (idx + 1) * fs]
        n_blk = len(blk)
        if n_blk <= 1:
            continue
        crossings = 0
        prev_neg = blk[0] < 0
        for s in blk[1:]:
            cur_neg = s < 0
            if cur_neg != prev_neg:
                crossings += 1
                prev_neg = cur_neg
        zcr_sum += crossings / float(n_blk - 1)
        zcr_frames += 1
    return zcr_frames > 0 and (zcr_sum / float(zcr_frames)) >= _STEADY_NOISE_MIN_ZCR


def _plan_silence_trim(
    samples: Sequence[int],
    preset: _TrimPreset,
    *,
    speech_dbfs: float | None = None,
) -> list[tuple[int, int]]:
    """Plan kept sample ranges for conservative long-pause & edge-silence trimming.

    Returns an empty list when trimming should be bypassed (duration < 4 s, no
    eligible silent spans, or total removable silence < 1.0 s).
    """
    total_samples = len(samples)
    if total_samples < _TRIM_MIN_INPUT_SAMPLES:
        return []

    fs = _SPLIT_FRAME_SAMPLES
    frame_db = _compute_frame_db(samples)

    n_frames = len(frame_db)
    sorted_db = sorted(frame_db)
    noise_db = sorted_db[int(0.08 * (n_frames - 1))]
    # Prefer voiced rms_dbfs when available so extreme thinking pauses (<15% speech) do not drag p85 into noise floor.
    speech_db = (
        speech_dbfs
        if speech_dbfs is not None
        else sorted_db[int(0.85 * (n_frames - 1))]
    )
    thresh_db = min(speech_db - 26.0, max(noise_db + 9.0, -53.0))

    is_silent = [db <= thresh_db for db in frame_db]
    runs: list[tuple[bool, int, int]] = []
    cur_val = is_silent[0]
    cur_start = 0
    for i in range(1, n_frames):
        if is_silent[i] != cur_val:
            runs.append((cur_val, cur_start, i))
            cur_val = is_silent[i]
            cur_start = i
    runs.append((cur_val, cur_start, n_frames))

    if len(runs) >= 3:
        for idx in range(1, len(runs) - 1):
            val, r_start, r_end = runs[idx]
            if (
                not val
                and (r_end - r_start) <= preset.max_bridge_frames
                and max(frame_db[r_start:r_end]) <= thresh_db + 8.0
            ):
                prev_len = runs[idx - 1][2] - runs[idx - 1][1]
                next_len = runs[idx + 1][2] - runs[idx + 1][1]
                if prev_len >= _TRIM_BRIDGE_SIDE_FRAMES and next_len >= _TRIM_BRIDGE_SIDE_FRAMES:
                    for j in range(r_start, r_end):
                        is_silent[j] = True

    cuts: list[tuple[int, int]] = []
    run_s = -1
    for i in range(n_frames + 1):
        sil = is_silent[i] if i < n_frames else False
        if sil:
            if run_s < 0:
                run_s = i
        elif run_s >= 0:
            s_start = run_s * fs
            s_end = total_samples if i >= n_frames else i * fs
            seg_len = s_end - s_start
            if s_start == 0 and s_end == total_samples:
                return []
            if s_start == 0:
                if seg_len > preset.lead_keep_samples + _TRIM_EDGE_MARGIN_SAMPLES:
                    cuts.append((0, s_end - preset.lead_keep_samples))
            elif s_end == total_samples:
                if seg_len > preset.trail_keep_samples + _TRIM_EDGE_MARGIN_SAMPLES:
                    cuts.append((s_start + preset.trail_keep_samples, total_samples))
            elif seg_len >= preset.min_pause_samples:
                cuts.append((s_start + preset.keep_after_samples, s_end - preset.keep_before_samples))
            run_s = -1

    if not cuts or sum(ce - cs for cs, ce in cuts) < _TRIM_MIN_SAVING_SAMPLES:
        return []

    ranges: list[tuple[int, int]] = []
    cursor = 0
    for cut_s, cut_e in cuts:
        if cut_s > cursor:
            ranges.append((cursor, cut_s))
        cursor = cut_e
    if cursor < total_samples:
        ranges.append((cursor, total_samples))
    return ranges


def _splice_with_crossfade(
    samples: array.array[int] | Sequence[int],
    ranges: Sequence[tuple[int, int]],
    *,
    fade_samples: int = _TRIM_CROSSFADE_SAMPLES,
) -> array.array[int]:
    """Concatenate kept sample ranges with integer linear crossfade at internal splice points."""
    out = array.array("h")
    for idx, (r_start, r_end) in enumerate(ranges):
        if idx == 0 or fade_samples <= 0:
            out.extend(samples[r_start:r_end])
            continue
        fade = min(fade_samples, len(out), r_end - r_start)
        if fade > 0:
            out_base = len(out) - fade
            denom = fade + 1
            for i in range(fade):
                lv = out[out_base + i]
                rv = samples[r_start + i]
                out[out_base + i] = ((fade - i) * lv + (i + 1) * rv) // denom
        out.extend(samples[r_start + fade : r_end])
    return out


_FFMPEG_FALLBACK_PATHS: tuple[str, ...] = (
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/opt/local/bin/ffmpeg",
    "/home/linuxbrew/.linuxbrew/bin/ffmpeg",
)


def resolve_ffmpeg_bin(
    preferred: str = "/usr/bin/ffmpeg",
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    if preferred and os.path.isfile(preferred) and os.access(preferred, os.X_OK):
        return preferred
    src_env = os.environ if env is None else env
    raw_path = src_env.get("PATH")
    found = shutil.which("ffmpeg", path=raw_path) if raw_path is not None else shutil.which("ffmpeg")
    if found:
        return found
    if preferred == "/usr/bin/ffmpeg":
        raw_home = (src_env.get("HOME") or "").strip()
        local_ff = (
            str(Path(raw_home).expanduser() / ".local" / "bin" / "ffmpeg")
            if raw_home
            else (str(Path.home() / ".local" / "bin" / "ffmpeg") if env is None else "")
        )
        cands = (local_ff,) if is_hermetic_env(env) else (*_FFMPEG_FALLBACK_PATHS, local_ff)
        for cand in cands:
            if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    raise AudioError("ffmpeg binary not found (expected in PATH, /opt/homebrew/bin, /usr/local/bin, or /usr/bin/ffmpeg)")


def pack_pcm16_mono_wav(
    pcm_or_samples: bytes | bytearray | memoryview | array.array[int] | Sequence[int],
    *,
    sample_rate: int = TARGET_SAMPLE_RATE,
) -> bytes:
    """Pack little-endian s16le PCM bytes or native int16 samples into a valid RIFF WAV.

    Note: Python's ``wave.Wave_write.writeframes`` expects native-endian sample bytes and
    internally byte-swaps to little-endian on big-endian hosts.
    """
    if isinstance(pcm_or_samples, (bytes, bytearray, memoryview)):
        raw_le = bytes(pcm_or_samples)
        if len(raw_le) % 2 != 0:
            raw_le = raw_le[:-1]
        if sys.byteorder != "little":
            arr = array.array("h")
            arr.frombytes(raw_le)
            arr.byteswap()
            native_pcm = arr.tobytes()
        else:
            native_pcm = raw_le
    else:
        arr = (
            pcm_or_samples
            if isinstance(pcm_or_samples, array.array) and pcm_or_samples.typecode == "h"
            else array.array("h", pcm_or_samples)
        )
        native_pcm = arr.tobytes()

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(TARGET_CHANNELS)
        wf.setsampwidth(TARGET_SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(native_pcm)
    return buf.getvalue()


def _try_extract_fast_16k_mono_pcm(raw_bytes: bytes) -> bytes | None:
    """Directly extract PCM s16le frames if ``raw_bytes`` is already canonical 16k/mono/s16 WAV.

    Note: Python 3.10 ``wave.Wave_read.readframes`` converts 16-bit WAV samples into host
    endianness on big-endian machines, whereas ``ffmpeg -f s16le`` always emits little-endian
    ``s16le``. On big-endian hosts we swap back so ``decode_to_16k_mono_pcm`` always returns
    canonical ``s16le`` bytes.
    """
    if len(raw_bytes) < 44 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WAVE":
        return None
    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            if (
                wf.getnchannels() != TARGET_CHANNELS
                or wf.getsampwidth() != TARGET_SAMPLE_WIDTH
                or wf.getframerate() != TARGET_SAMPLE_RATE
                or wf.getcomptype() != "NONE"
            ):
                return None
            nframes = wf.getnframes()
            pcm = wf.readframes(nframes)
            if len(pcm) == 0 and len(raw_bytes) > 64 and nframes == 0:
                return None
            if len(pcm) % 2 != 0:
                pcm = pcm[:-1]
            if sys.byteorder != "little" and pcm:
                arr = array.array("h")
                arr.frombytes(pcm)
                arr.byteswap()
                pcm = arr.tobytes()
            return pcm
    except (wave.Error, EOFError, struct.error, RuntimeError):
        return None


def _decode_pcm16_via_ffmpeg(
    source_path: Path | None,
    raw_bytes: bytes | None,
    *,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = 30.0,
) -> bytes:
    exe = resolve_ffmpeg_bin(ffmpeg_bin)
    input_spec = str(source_path.resolve()) if source_path is not None else "pipe:0"
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        input_spec,
        "-ac",
        str(TARGET_CHANNELS),
        "-ar",
        str(TARGET_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=None if source_path is not None else raw_bytes,
            stdin=subprocess.DEVNULL if source_path is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_sec,
            check=False,
            **_os_compat.hidden_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        raise AudioError(f"ffmpeg decode timed out after {timeout_sec}s") from None
    except OSError as exc:
        raise AudioError(f"failed to execute ffmpeg: {exc}") from None

    if proc.returncode != 0:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        raise AudioError(f"ffmpeg decode failed (rc={proc.returncode}): {err_msg}")

    pcm = proc.stdout
    if len(pcm) % 2 != 0:
        pcm = pcm[:-1]
    return pcm


def decode_to_16k_mono_pcm(
    wav_input: bytes | bytearray | memoryview | str | Path,
    *,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = 30.0,
) -> bytes:
    """Decode WAV bytes or an audio file path into raw 16 kHz mono s16le PCM bytes."""
    source_path: Path | None = None
    if isinstance(wav_input, (str, Path)):
        source_path = Path(wav_input)
        try:
            raw_bytes = source_path.read_bytes()
        except OSError as exc:
            raise AudioError(f"cannot read audio file {source_path}: {exc}") from None
    elif isinstance(wav_input, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(wav_input)
    else:
        raise TypeError(f"unsupported wav_input type: {type(wav_input).__name__}")

    if not raw_bytes:
        return b""

    fast_pcm = _try_extract_fast_16k_mono_pcm(raw_bytes)
    if fast_pcm is not None:
        return fast_pcm

    return _decode_pcm16_via_ffmpeg(
        source_path,
        raw_bytes if source_path is None else None,
        ffmpeg_bin=ffmpeg_bin,
        timeout_sec=timeout_sec,
    )


def ensure_16k_mono_s16_wav(
    wav_input: bytes | bytearray | memoryview | str | Path,
    *,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = 30.0,
) -> bytes:
    """Return canonical 16 kHz 16-bit mono PCM WAV bytes without level scaling."""
    pcm = decode_to_16k_mono_pcm(wav_input, ffmpeg_bin=ffmpeg_bin, timeout_sec=timeout_sec)
    return pack_pcm16_mono_wav(pcm, sample_rate=TARGET_SAMPLE_RATE)


@dataclass(frozen=True)
class _FfmpegPipeResult:
    stdout_chunks: tuple[bytes, ...]
    returncode: int | None
    aborted: bool
    timed_out: bool
    too_long: bool
    stdin_ok: bool
    stdout_eof: bool
    stdout_err: bool
    stderr_err: bool
    stderr_has_error: bool


def _run_bounded_ffmpeg_pipe(
    cmd: Sequence[str],
    *,
    safe_env: Mapping[str, str],
    deadline: float | None = None,
    relative_timeout_sec: float | None = None,
    stdin_bytes: bytes | None = None,
    max_stdout_bytes: int | None = None,
    check_stderr: bool = False,
    pass_fds: tuple[int, ...] = (),
    thread_prefix: str = "avi-ff",
    eff_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> _FfmpegPipeResult:
    """Run a bounded ffmpeg child process tree with 64 KiB pipe pumps and deterministic teardown."""
    popen_kw: dict[str, Any] = {
        "stdin": subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE if check_stderr else subprocess.DEVNULL,
        "env": dict(safe_env),
    }
    if pass_fds:
        popen_kw["pass_fds"] = pass_fds
    tree = _os_compat.spawn_process_tree(list(cmd), popen_fn=subprocess.Popen, **popen_kw)

    proc = tree.proc
    stdin_pipe = proc.stdin
    stdout_pipe = proc.stdout
    stderr_pipe = getattr(proc, "stderr", None) if check_stderr else None
    proc_lock = threading.Lock()
    done = too_long = timed_out = stdout_eof = stdout_err = stderr_err = stderr_has_error = False
    stdin_ok = stdin_bytes is None
    total_out = 0
    aborted_evt, wake_evt = threading.Event(), threading.Event()
    chunks: list[bytes] = []
    started: list[threading.Thread] = []
    t_in: threading.Thread | None = None
    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None

    def _abort_tree() -> None:
        aborted_evt.set()
        wake_evt.set()
        with proc_lock:
            if not done:
                tree.terminate(hard=True)

    def _feed_stdin() -> None:
        nonlocal stdin_ok
        if stdin_pipe is None or stdin_bytes is None:  # pragma: no cover - guarded by caller
            return
        wrote_all = False
        try:
            view = memoryview(stdin_bytes)
            for off in range(0, len(view), 65536):
                if aborted_evt.is_set():
                    break
                stdin_pipe.write(view[off : off + 65536])
            else:
                if not aborted_evt.is_set():
                    stdin_pipe.flush()
                    wrote_all = True
        except (OSError, ValueError):
            pass
        finally:
            close_ok = False
            try:
                stdin_pipe.close()
                close_ok = True
            except (OSError, ValueError):  # pragma: no cover - cleanup best effort
                pass
            if wrote_all and close_ok and not aborted_evt.is_set():
                stdin_ok = True
            wake_evt.set()

    def _drain_stdout() -> None:
        nonlocal total_out, too_long, stdout_eof, stdout_err
        if stdout_pipe is None:  # pragma: no cover - PIPE always attached by Popen
            return
        try:
            while True:
                buf = stdout_pipe.read(65536)
                if not buf:
                    stdout_eof = True
                    break
                total_out += len(buf)
                if max_stdout_bytes is not None and total_out > max_stdout_bytes:
                    too_long = True
                    _abort_tree()
                    break
                chunks.append(buf)
        except (OSError, ValueError):
            stdout_err = True
        finally:
            try:
                stdout_pipe.close()
            except (OSError, ValueError):  # pragma: no cover - cleanup best effort
                pass
            wake_evt.set()

    def _drain_stderr() -> None:
        nonlocal stderr_err, stderr_has_error
        if stderr_pipe is None:  # pragma: no cover - PIPE always attached by Popen
            return
        try:
            # Drain to EOF without retaining or echoing raw stderr bytes.
            while buf := stderr_pipe.read(4096):
                if not stderr_has_error and buf.strip():
                    stderr_has_error = True
        except (OSError, ValueError):
            stderr_err = True
        finally:
            try:
                stderr_pipe.close()
            except (OSError, ValueError):  # pragma: no cover - cleanup best effort
                pass
            wake_evt.set()

    cancel_ctx = (
        cancel_token.on_cancel(_abort_tree)
        if cancel_token is not None
        else contextlib.nullcontext()
    )
    try:
        if stdin_bytes is not None:
            t_in = threading.Thread(target=_feed_stdin, name=f"{thread_prefix}-stdin", daemon=True)
            t_in.start()
            started.append(t_in)
        t_out = threading.Thread(target=_drain_stdout, name=f"{thread_prefix}-stdout", daemon=True)
        t_out.start()
        started.append(t_out)
        if stderr_pipe is not None:
            t_err = threading.Thread(target=_drain_stderr, name=f"{thread_prefix}-stderr", daemon=True)
            t_err.start()
            started.append(t_err)

        eff_deadline = (
            float(deadline)
            if deadline is not None
            else (clock_fn() + float(relative_timeout_sec or 0.0))
        )
        with cancel_ctx:
            while True:
                wake_evt.clear()
                if eff_cancelled is not None and eff_cancelled():
                    _abort_tree()
                    break
                if too_long or aborted_evt.is_set():
                    break
                if (
                    (t_in is None or not t_in.is_alive())
                    and not t_out.is_alive()
                    and (t_err is None or not t_err.is_alive())
                ):
                    with proc_lock:
                        if proc.poll() is not None:
                            done = True
                            break
                rem = eff_deadline - clock_fn()
                if rem <= 0.0:
                    timed_out = True
                    _abort_tree()
                    break
                wake_evt.wait(timeout=min(0.05, rem))
    finally:
        with proc_lock:
            if not done:
                aborted_evt.set()
                tree.terminate(hard=True)
                done = True
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:  # pragma: no cover - unkillable child timeout
            pass
        for th in started:
            th.join(timeout=1.0)
        for pipe, th in ((stdin_pipe, t_in), (stdout_pipe, t_out), (stderr_pipe, t_err)):
            if pipe is not None and (th is None or th not in started or not th.is_alive()):
                try:
                    pipe.close()
                except (OSError, ValueError):  # pragma: no cover - already closed
                    pass
        tree.close()

    return _FfmpegPipeResult(
        stdout_chunks=tuple(chunks),
        returncode=proc.returncode,
        aborted=aborted_evt.is_set(),
        timed_out=timed_out,
        too_long=too_long,
        stdin_ok=stdin_ok,
        stdout_eof=stdout_eof,
        stdout_err=stdout_err,
        stderr_err=stderr_err,
        stderr_has_error=stderr_has_error,
    )


def encode_wav_to_mp3_bytes(
    wav_bytes: bytes,
    *,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = 15.0,
    bitrate_kbps: int = 64,
    env: Mapping[str, str] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> bytes | None:
    """Compress PCM WAV bytes in-memory to 16 kHz mono MP3 (default 64 kbps); returns None on failure, cancel, or non-shrink."""
    if (
        isinstance(bitrate_kbps, bool)
        or not isinstance(bitrate_kbps, int)
        or not (8 <= bitrate_kbps <= 320)
    ):
        raise ValueError(f"bitrate_kbps must be an int in [8, 320], got {bitrate_kbps!r}")
    eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
    if (
        not wav_bytes
        or timeout_sec <= 0
        or (eff_cancelled is not None and eff_cancelled())
    ):
        return None
    try:
        exe = resolve_ffmpeg_bin(ffmpeg_bin, env=env)
        safe_env = _os_compat.filter_child_env(
            os.environ if env is None else env, allowed_keys=_SAFE_FFMPEG_ENV_KEYS
        )
        cmd = [
            exe, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "wav", "-i", "pipe:0", "-vn", "-ac", "1", "-ar", str(TARGET_SAMPLE_RATE),
            "-c:a", "libmp3lame", "-b:a", f"{bitrate_kbps}k", "-f", "mp3", "pipe:1",
        ]
        res = _run_bounded_ffmpeg_pipe(
            cmd, safe_env=safe_env, relative_timeout_sec=float(timeout_sec),
            stdin_bytes=wav_bytes, check_stderr=False, thread_prefix="avi-mp3",
            eff_cancelled=eff_cancelled, cancel_token=cancel_token, clock_fn=clock_fn,
        )
    except Exception:
        return None

    if res.aborted or not res.stdin_ok or res.stdout_err or not res.stdout_eof or res.returncode != 0:
        return None
    out = b"".join(res.stdout_chunks)
    if not out or len(out) >= len(wav_bytes):
        return None
    return out


def process_wav(
    wav_input: bytes | bytearray | memoryview | str | Path,
    audio_cfg: AudioConfig | None = None,
    *,
    floor_dbfs: float | None = None,
    target_dbfs: float | None = None,
    max_gain_db: float | None = None,
    min_duration_sec: float | None = None,
    min_voiced_sec: float | None = None,
    silence_trim: str | None = None,
    reject_steady_noise: bool = False,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = 30.0,
) -> AudioGateResult:
    """Gate silence/short clips, optionally trim long pauses, and normalize voiced RMS to ``target_dbfs``."""
    cfg = audio_cfg or AudioConfig()
    eff_floor = cfg.floor_dbfs if floor_dbfs is None else floor_dbfs
    eff_target = cfg.target_dbfs if target_dbfs is None else target_dbfs
    eff_max_gain = cfg.max_gain_db if max_gain_db is None else max_gain_db
    eff_min_dur = cfg.min_duration_sec if min_duration_sec is None else min_duration_sec
    eff_min_voiced = cfg.min_voiced_sec if min_voiced_sec is None else min_voiced_sec
    eff_trim = (cfg.silence_trim if silence_trim is None else silence_trim).strip().lower()

    pcm_bytes = decode_to_16k_mono_pcm(
        wav_input, ffmpeg_bin=ffmpeg_bin, timeout_sec=timeout_sec
    )
    samples = array.array("h")
    samples.frombytes(pcm_bytes)
    if sys.byteorder != "little":
        samples.byteswap()

    total_samples = len(samples)
    duration_sec = total_samples / float(TARGET_SAMPLE_RATE)
    all_zero = total_samples > 0 and all(s == 0 for s in samples)

    thr = 10.0 ** (eff_floor / 20.0)
    thr_int = thr * 32768.0
    voiced = [s for s in samples if abs(s) > thr_int]
    voiced_count = len(voiced)
    voiced_sec = voiced_count / float(TARGET_SAMPLE_RATE)

    if duration_sec < eff_min_dur:
        return AudioGateResult(
            passed=False,
            reason="too_short",
            wav_bytes=b"",
            duration_sec=duration_sec,
            voiced_sec=voiced_sec,
            rms_dbfs=-200.0,
            gain_db=0.0,
            all_zero=all_zero,
        )

    if voiced_sec < eff_min_voiced or voiced_count == 0:
        return AudioGateResult(
            passed=False,
            reason="silence",
            wav_bytes=b"",
            duration_sec=duration_sec,
            voiced_sec=voiced_sec,
            rms_dbfs=-200.0,
            gain_db=0.0,
            all_zero=all_zero,
        )

    # Sparse sigh / ambient-click filter for long mostly-silent recordings (e.g. 28.8s with <3% scattered noise):
    # Short clips (<8s) and normal/whispered speech (>=5% voiced) bypass this check with zero overhead.
    if total_samples >= 8 * TARGET_SAMPLE_RATE and voiced_count * 20 < total_samples:
        fr = _SPLIT_FRAME_SAMPLES  # 320 samples = 20ms @ 16kHz
        win_frames = 75            # 1.5s sliding window
        frame_voiced = [
            sum(1 for s in samples[off : off + fr] if abs(s) > thr_int)
            for off in range(0, total_samples, fr)
        ]
        cur_win = sum(frame_voiced[:win_frames])
        best_win = cur_win
        for idx in range(win_frames, len(frame_voiced)):
            cur_win += frame_voiced[idx] - frame_voiced[idx - win_frames]
            if cur_win > best_win:
                best_win = cur_win
        max_win_voiced_sec = best_win / float(TARGET_SAMPLE_RATE)
        concentration = best_win / float(voiced_count)
        strong_peak_thr = thr_int * (10.0 ** (10.0 / 20.0))  # floor_dbfs + 10 dB
        has_clear_peak = (
            (eff_floor + 10.0 >= 0.0)
            or max(abs(max(voiced)), abs(min(voiced))) > strong_peak_thr
        )
        if not has_clear_peak or (max_win_voiced_sec < 0.45 and concentration < 0.65):
            return AudioGateResult(
                passed=False,
                reason="silence",
                wav_bytes=b"",
                duration_sec=duration_sec,
                voiced_sec=voiced_sec,
                rms_dbfs=-200.0,
                gain_db=0.0,
                all_zero=False,
            )

    mean_sq = sum(s * s for s in voiced) / (voiced_count * (32768.0 * 32768.0))
    rms = math.sqrt(mean_sq)
    rms_dbfs = 20.0 * math.log10(max(rms, 1e-10))

    if reject_steady_noise and _is_steady_noise_pcm(
        samples,
        duration_sec=duration_sec,
        eff_floor=eff_floor,
        rms_dbfs=rms_dbfs,
        voiced=voiced,
    ):
        return AudioGateResult(
            passed=False,
            reason="silence",
            wav_bytes=b"",
            duration_sec=duration_sec,
            voiced_sec=voiced_sec,
            rms_dbfs=rms_dbfs,
            gain_db=0.0,
            all_zero=False,
            steady_noise_gated=True,
        )

    gain_db = min(eff_target - rms_dbfs, eff_max_gain)
    scale = 10.0 ** (gain_db / 20.0)

    work_samples = samples
    trimmed_sec = 0.0
    trim_cuts = 0
    preset = _TRIM_PRESETS.get(eff_trim)
    if preset is not None:
        keep_ranges = _plan_silence_trim(samples, preset, speech_dbfs=rms_dbfs)
        if keep_ranges:
            trim_cuts = (
                (len(keep_ranges) - 1)
                + (1 if keep_ranges[0][0] > 0 else 0)
                + (1 if keep_ranges[-1][1] < total_samples else 0)
            )
            work_samples = _splice_with_crossfade(samples, keep_ranges)
            trimmed_sec = max(0.0, (total_samples - len(work_samples)) / float(TARGET_SAMPLE_RATE))

    hi = PEAK_LIMIT_INT16
    lo = -PEAK_LIMIT_INT16
    out_samples = array.array(
        "h",
        (
            hi
            if (scaled := int(round(s * scale))) > hi
            else (lo if scaled < lo else scaled)
            for s in work_samples
        ),
    )

    out_wav = pack_pcm16_mono_wav(out_samples, sample_rate=TARGET_SAMPLE_RATE)
    return AudioGateResult(
        passed=True,
        reason="ok",
        wav_bytes=out_wav,
        duration_sec=duration_sec,
        voiced_sec=voiced_sec,
        rms_dbfs=rms_dbfs,
        gain_db=gain_db,
        all_zero=False,
        trimmed_sec=trimmed_sec,
        trim_cuts=trim_cuts,
    )


@dataclass(frozen=True)
class WavChunkInfo:
    index: int
    start_sec: float
    end_sec: float
    duration_sec: float
    cut_reason: str  # "single" | "pause_300ms" | "pause_100ms" | "valley" | "tail"
    cut_dbfs: float
    silence_dbfs: float
    wav_bytes: bytes


def _pick_cut_frame(
    frame_db: Sequence[float],
    win_start: int,
    win_end: int,
    silence_db: float,
) -> tuple[int, str, float]:
    """Pick the cleanest pause frame inside ``[win_start, win_end)`` (300ms -> 100ms -> energy valley)."""
    silent_runs: list[tuple[int, int]] = []
    run_s = -1
    for i in range(win_start, win_end):
        if frame_db[i] <= silence_db:
            if run_s < 0:
                run_s = i
        elif run_s >= 0:
            silent_runs.append((run_s, i))
            run_s = -1
    if run_s >= 0:
        silent_runs.append((run_s, win_end))

    for min_run, reason in ((15, "pause_300ms"), (5, "pause_100ms")):
        cands = [seg for seg in silent_runs if (seg[1] - seg[0]) >= min_run]
        if cands:
            # Once a pause is >=700ms (35 frames, >=350ms silence on each side), prefer later sentence stops near win_end
            best_s, best_e = max(cands, key=lambda seg: (min(seg[1] - seg[0], 35), seg[1]))
            mid = max(win_start, min(win_end, (best_s + best_e) // 2))
            avg_db = sum(frame_db[best_s:best_e]) / max(1, best_e - best_s)
            return mid, reason, avg_db

    # Continuous rapid speech fallback: 160 ms (8-frame) minimum-energy valley across the full search window
    span = win_end - win_start
    if span <= 0:
        return win_end, "valley", frame_db[min(win_end, len(frame_db) - 1)]
    w = min(8, span)
    cur_sum = sum(frame_db[win_start : win_start + w])
    best_sum, best_idx = cur_sum, win_start
    for idx in range(win_start + 1, win_end - w + 1):
        cur_sum += frame_db[idx + w - 1] - frame_db[idx - 1]
        if cur_sum <= best_sum:
            best_sum, best_idx = cur_sum, idx
    mid = max(win_start, min(win_end, best_idx + w // 2))
    return mid, "valley", best_sum / float(w)


def inspect_wav_chunks(
    wav_input: bytes | bytearray | memoryview | str | Path,
    *,
    max_chunk_sec: float = DEFAULT_MAX_CHUNK_SEC,
    search_window_sec: float = DEFAULT_SEARCH_WINDOW_SEC,
    floor_dbfs: float = -50.0,
) -> list[WavChunkInfo]:
    """Split long 16 kHz mono WAV audio at natural pauses and return full diagnostic metadata + WAV bytes."""
    raw_bytes = bytes(wav_input) if isinstance(wav_input, (bytes, bytearray, memoryview)) else None
    fast_pcm = _try_extract_fast_16k_mono_pcm(raw_bytes) if raw_bytes is not None else None
    pcm_bytes = fast_pcm if fast_pcm is not None else decode_to_16k_mono_pcm(wav_input)
    if not pcm_bytes:
        return []

    samples = array.array("h")
    samples.frombytes(pcm_bytes)
    if sys.byteorder != "little":
        samples.byteswap()

    total_samples = len(samples)
    total_sec = total_samples / float(TARGET_SAMPLE_RATE)
    max_samples = max(_SPLIT_FRAME_SAMPLES * 5, int(round(max_chunk_sec * TARGET_SAMPLE_RATE)))
    if total_samples <= max_samples:
        single_wav = (
            raw_bytes
            if (raw_bytes is not None and fast_pcm is not None)
            else pack_pcm16_mono_wav(samples, sample_rate=TARGET_SAMPLE_RATE)
        )
        return [
            WavChunkInfo(
                index=0,
                start_sec=0.0,
                end_sec=total_sec,
                duration_sec=total_sec,
                cut_reason="single",
                cut_dbfs=floor_dbfs,
                silence_dbfs=floor_dbfs,
                wav_bytes=single_wav,
            )
        ]

    fs = _SPLIT_FRAME_SAMPLES
    full_scale_sq = 32768.0 * 32768.0
    frame_db: list[float] = []
    for off in range(0, total_samples, fs):
        blk = samples[off : off + fs]
        if not blk:
            break
        msq = sum(s * s for s in blk) / (len(blk) * full_scale_sq)
        frame_db.append(10.0 * math.log10(msq) if msq > 1e-12 else -120.0)

    n_frames = len(frame_db)
    sorted_db = sorted(frame_db)
    p08_db = sorted_db[int(0.08 * (n_frames - 1))]
    p85_db = sorted_db[int(0.85 * (n_frames - 1))]
    upper_cap = min(-26.0, max(floor_dbfs, p85_db - 8.0))
    silence_db = min(upper_cap, max(floor_dbfs, p08_db + 6.0))

    max_frames = max(5, max_samples // fs)
    lookback_frames = min(max(1, int(round(search_window_sec * 50.0))), max(1, int(max_frames * 0.35)))
    min_tail_frames = min(250, max(5, max_frames // 6))

    ranges: list[tuple[int, int, str, float]] = []
    cur = 0
    while cur < n_frames:
        rem = n_frames - cur
        if rem <= max_frames:
            tail_db = frame_db[-1] if frame_db else silence_db
            ranges.append((cur, n_frames, "tail", tail_db))
            break
        eff_min_tail = min(min_tail_frames, rem // 2)
        win_end = min(cur + max_frames, n_frames - eff_min_tail)
        win_start = max(cur + 1, win_end - lookback_frames)
        cut, reason, cut_db = _pick_cut_frame(frame_db, win_start, win_end, silence_db)
        if cut <= cur:
            cut = win_end
        ranges.append((cur, cut, reason, cut_db))
        cur = cut

    out_infos: list[WavChunkInfo] = []
    for idx, (f_start, f_end, reason, cut_db) in enumerate(ranges):
        s_idx = f_start * fs
        e_idx = total_samples if idx == len(ranges) - 1 else min(total_samples, f_end * fs)
        if e_idx > s_idx:
            s_sec = s_idx / float(TARGET_SAMPLE_RATE)
            e_sec = e_idx / float(TARGET_SAMPLE_RATE)
            out_infos.append(
                WavChunkInfo(
                    index=len(out_infos),
                    start_sec=s_sec,
                    end_sec=e_sec,
                    duration_sec=e_sec - s_sec,
                    cut_reason=reason,
                    cut_dbfs=cut_db,
                    silence_dbfs=silence_db,
                    wav_bytes=pack_pcm16_mono_wav(samples[s_idx:e_idx], sample_rate=TARGET_SAMPLE_RATE),
                )
            )
    return out_infos


def split_wav_chunks(
    wav_input: bytes | bytearray | memoryview | str | Path,
    *,
    max_chunk_sec: float = DEFAULT_MAX_CHUNK_SEC,
    search_window_sec: float = DEFAULT_SEARCH_WINDOW_SEC,
    floor_dbfs: float = -50.0,
) -> list[bytes]:
    """Split long 16 kHz mono WAV audio at natural silent pauses so every chunk is <= ``max_chunk_sec``."""
    return [
        c.wav_bytes
        for c in inspect_wav_chunks(
            wav_input,
            max_chunk_sec=max_chunk_sec,
            search_window_sec=search_window_sec,
            floor_dbfs=floor_dbfs,
        )
    ]


def get_failed_audio_dir(runtime_dir: Path, *, create: bool = False) -> Path:
    if create:
        base = ensure_secure_dir(Path(runtime_dir))
        return ensure_secure_dir(base / "failed")
    return Path(runtime_dir) / "failed"


def _sanitize_failed_label(raw: str) -> str:
    cleaned = _FAILED_LABEL_CLEAN_RE.sub("-", (raw or "").strip()).strip("-_")
    return cleaned[:32]


def _is_safe_real_dir(path: Path) -> bool:
    """Return True iff ``path`` is an existing real directory (not a symlink or NTFS junction) owned by current UID."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if _os_compat.is_reparse_link(st) or not stat.S_ISDIR(st.st_mode):
        return False
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and st.st_uid != geteuid():
        return False
    return True


def _lstat_safe_regular_file(path: Path) -> os.stat_result | None:
    """Return ``lstat`` result iff ``path`` is a regular file (never a symlink/reparse link or dir)."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if _os_compat.is_reparse_link(st) or not stat.S_ISREG(st.st_mode):
        return None
    return st


def prune_failed_audio_dir(
    failed_dir: Path,
    *,
    now_ts: float | None = None,
    max_files: int = FAILED_AUDIO_MAX_FILES,
    max_age_sec: float = FAILED_AUDIO_MAX_AGE_SEC,
) -> None:
    if not _is_safe_real_dir(failed_dir):
        return
    now = time.time() if now_ts is None else now_ts
    alive: list[tuple[float, str, Path]] = []
    try:
        entries = list(failed_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        st = _lstat_safe_regular_file(entry)
        if st is None:
            continue
        if entry.name.startswith("."):
            if (entry.name.endswith(".tmp") or entry.name.startswith(".rec-")) and (now - st.st_mtime) > 600.0:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        if not entry.name.lower().endswith(".wav"):
            continue
        if max_age_sec > 0 and (now - st.st_mtime) > max_age_sec:
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        alive.append((st.st_mtime, entry.name, entry))

    if max_files >= 0 and len(alive) > max_files:
        alive.sort(key=lambda item: (item[0], item[1]))
        for _, _, old_path in alive[: len(alive) - max_files]:
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass


def save_failed_audio(
    wav_bytes: bytes,
    runtime_dir: Path,
    *,
    duration_sec: float = 0.0,
    label: str = "",
    now_ts: float | None = None,
    max_files: int = FAILED_AUDIO_MAX_FILES,
    max_age_sec: float = FAILED_AUDIO_MAX_AGE_SEC,
) -> Path | None:
    """Atomically persist a failed normalized WAV under ``<runtime_dir>/failed/`` (0600, ring-pruned)."""
    if not wav_bytes:
        return None
    try:
        fdir = get_failed_audio_dir(runtime_dir, create=True)
        ts = time.time() if now_ts is None else now_ts
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))
        dur_tag = f"{max(1, int(round(duration_sec)))}s" if duration_sec > 0 else "wav"
        clean_lbl = _sanitize_failed_label(label)
        stem = f"{stamp}_{dur_tag}_{clean_lbl}" if clean_lbl else f"{stamp}_{dur_tag}"
        tmp = fdir / f".{stem}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
        fd = os.open(
            str(tmp),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(wav_bytes)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            if now_ts is not None:
                os.utime(tmp, (ts, ts))
            target: Path | None = None
            for suffix_idx in range(1, 100):
                cand = fdir / (f"{stem}.wav" if suffix_idx == 1 else f"{stem}_{suffix_idx}.wav")
                try:
                    os.link(tmp, cand)
                    target = cand
                    break
                except FileExistsError:
                    continue
                except OSError:
                    if not cand.exists():
                        os.replace(tmp, cand)
                        target = cand
                        break
            if target is None:
                return None
        finally:
            tmp.unlink(missing_ok=True)
        prune_failed_audio_dir(fdir, now_ts=ts, max_files=max_files, max_age_sec=max_age_sec)
        return target
    except Exception:
        return None


def list_failed_audios(
    runtime_dir: Path,
    *,
    now_ts: float | None = None,
    max_age_sec: float | None = FAILED_AUDIO_MAX_AGE_SEC,
) -> list[Path]:
    """Return unexpired saved failed WAV paths ordered newest-first (read-only; does not mutate disk)."""
    fdir = get_failed_audio_dir(runtime_dir, create=False)
    if not _is_safe_real_dir(fdir):
        return []
    now = time.time() if now_ts is None else now_ts
    enforce_ttl = max_age_sec is not None and max_age_sec > 0
    items: list[tuple[float, str, Path]] = []
    try:
        for entry in fdir.iterdir():
            if entry.name.startswith(".") or not entry.name.lower().endswith(".wav"):
                continue
            st = _lstat_safe_regular_file(entry)
            if st is None:
                continue
            if st.st_size <= 0:
                continue
            if enforce_ttl and (now - st.st_mtime) > max_age_sec:
                continue
            items.append((st.st_mtime, entry.name, entry))
    except OSError:
        return []
    items.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [p for _, _, p in items]


def resolve_failed_audio(
    runtime_dir: Path,
    selector: str | None = None,
    *,
    now_ts: float | None = None,
    max_age_sec: float | None = FAILED_AUDIO_MAX_AGE_SEC,
) -> Path:
    """Resolve a failed audio file by path, 1-based index (1=newest), filename, or unique substring."""
    sel = (selector or "").strip()
    if sel and (os.sep in sel or (os.altsep and os.altsep in sel) or sel.startswith("~") or sel.lower().endswith(".wav")):
        cand = Path(sel).expanduser()
        if cand.is_file():
            fdir = get_failed_audio_dir(runtime_dir, create=False)
            in_failed_dir = False
            try:
                cand.resolve().relative_to(fdir.resolve())
                in_failed_dir = True
            except (OSError, ValueError):
                in_failed_dir = False
            if in_failed_dir and max_age_sec is not None and max_age_sec > 0:
                now = time.time() if now_ts is None else now_ts
                try:
                    st = cand.stat()
                except OSError:
                    raise FileNotFoundError(f"failed audio is unreadable: {cand}") from None
                if (now - st.st_mtime) > max_age_sec:
                    raise FileNotFoundError(
                        f"failed audio has expired (>24h TTL): {cand.name} (run 'agent-voice-input retry --list')"
                    )
            return cand
    items = list_failed_audios(runtime_dir, now_ts=now_ts, max_age_sec=max_age_sec)
    if not items:
        raise FileNotFoundError(f"no saved failed audio found in {get_failed_audio_dir(runtime_dir)}")
    if not sel:
        return items[0]
    if sel.isascii() and sel.isdigit():
        idx = int(sel)
        if idx < 1 or idx > len(items):
            raise FileNotFoundError(f"failed audio index {idx} out of range (available: 1..{len(items)})")
        return items[idx - 1]
    exact = [p for p in items if p.name == sel or p.stem == sel]
    if len(exact) == 1:
        return exact[0]
    substr = [p for p in items if sel.lower() in p.name.lower()]
    if len(substr) == 1:
        return substr[0]
    if len(substr) > 1:
        names = ", ".join(p.name for p in substr[:5])
        raise FileNotFoundError(f"ambiguous failed audio selector {sel!r} matched {len(substr)} files: {names}")
    raise FileNotFoundError(f"no failed audio matching {sel!r} (run 'agent-voice-input retry --list')")


SAVED_RECORDING_EXTS: tuple[str, ...] = (".mp3", ".m4a", ".wav")
_ARCHIVE_AUDIO_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4,}\.(?:mp3|m4a|wav)$", re.IGNORECASE)
_TRANSCRIPT_WRITE_LOCK = threading.Lock()


def _is_saved_recording_entry(entry: Path) -> bool:
    name = entry.name
    if name.startswith(".") or not name.lower().endswith(SAVED_RECORDING_EXTS):
        return False
    return bool(name.startswith("rec-") or _ARCHIVE_AUDIO_ID_RE.match(name))


def prune_saved_recordings_dir(
    recordings_dir: Path,
    *,
    max_count: int = 1000,
    now_ts: float | None = None,
) -> None:
    """Retain at most ``max_count`` newest archived audio files (new ``<id>.*`` & legacy ``rec-*``); 0 disables pruning."""
    if not _is_safe_real_dir(recordings_dir):
        return
    now = time.time() if now_ts is None else now_ts
    eff_max = int(max_count)
    alive: list[tuple[int, str, Path]] = []
    try:
        entries = list(recordings_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        st = _lstat_safe_regular_file(entry)
        if st is None:
            continue
        if entry.name.startswith("."):
            if (entry.name.endswith(".tmp") or entry.name.startswith(".rec-")) and (now - st.st_mtime) > 600.0:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        if eff_max > 0 and _is_saved_recording_entry(entry):
            alive.append((st.st_mtime_ns, entry.name, entry))

    if eff_max > 0 and len(alive) > eff_max:
        alive.sort(key=lambda item: (item[0], item[1]))
        for _, _, old_path in alive[: len(alive) - eff_max]:
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass


def list_saved_recordings(recordings_dir: Path) -> list[Path]:
    """Return archived audio files (``<id>.*`` and legacy ``rec-*``) ordered newest-first (read-only)."""
    if not _is_safe_real_dir(recordings_dir):
        return []
    items: list[tuple[int, str, Path]] = []
    try:
        for entry in recordings_dir.iterdir():
            if not _is_saved_recording_entry(entry):
                continue
            st = _lstat_safe_regular_file(entry)
            if st is None:
                continue
            if st.st_size > 0:
                items.append((st.st_mtime_ns, entry.name, entry))
    except OSError:
        return []
    items.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [p for _, _, p in items]


def _write_temp_0600(path: Path, data: bytes) -> None:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    binary = getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow | binary, 0o600)
    closed = False
    try:
        _os_compat.fchmod_private(fd, 0o600)
        fobj = os.fdopen(fd, "wb")
        closed = True
        with fobj as f:
            f.write(data)
            f.flush()
    except Exception:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _run_ffmpeg_transcode(
    cmd: list[str],
    *,
    timeout_sec: float,
    stop_evt: threading.Event | None = None,
    shutdown_grace_sec: float = 1.5,
) -> tuple[int | None, bool]:
    """Run ``ffmpeg`` transcode, honoring both ``timeout_sec`` and optional cooperative ``stop_evt``.

    Returns ``(returncode, timed_out_or_aborted)``.
    """
    if stop_evt is None:
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout_sec,
                check=False,
                **_os_compat.hidden_subprocess_kwargs(),
            )
            return int(proc.returncode), False
        except (subprocess.TimeoutExpired, OSError):
            return None, True

    eff_grace = max(0.0, float(shutdown_grace_sec))
    if stop_evt.is_set() and eff_grace <= 0.0:
        return None, True

    try:
        pop = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_os_compat.hidden_subprocess_kwargs(),
        )
    except OSError:
        return None, True

    hard_dl = time.monotonic() + max(0.05, float(timeout_sec))
    shutdown_dl: float | None = None
    aborted = False
    try:
        while pop.poll() is None:
            now_m = time.monotonic()
            if stop_evt.is_set() and shutdown_dl is None:
                shutdown_dl = min(hard_dl, now_m + eff_grace)
            eff_dl = shutdown_dl if shutdown_dl is not None else hard_dl
            rem = eff_dl - now_m
            if rem <= 0.0:
                aborted = True
                break
            try:
                pop.wait(timeout=min(0.05, rem))
            except subprocess.TimeoutExpired:
                pass
        return (None, True) if aborted else (pop.returncode, False)
    finally:
        if pop.poll() is None:
            try:
                pop.terminate()
            except OSError:
                pass
            try:
                pop.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                try:
                    pop.kill()
                except OSError:
                    pass
                try:
                    pop.wait(timeout=1.0)
                except subprocess.TimeoutExpired:  # pragma: no cover - unkillable D-state process
                    pass


def archive_recording_audio(
    raw_wav_bytes: bytes,
    recordings_dir: Path,
    *,
    max_count: int = 1000,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    now_ts: float | None = None,
    timeout_sec: float = 15.0,
    utterance_id: str = "",
    stop_evt: threading.Event | None = None,
    shutdown_grace_sec: float = 1.5,
) -> Path | None:
    """Compress voiced WAV to 16 kHz mono 64 kbps MP3 (fallback AAC .m4a / .wav) as ``<id>.<ext>`` (0600)."""
    if not raw_wav_bytes:
        return None
    tmp_in: Path | None = None
    tmp_candidates: list[Path] = []
    try:
        ensure_app_dir(recordings_dir.parent, create=True)
        rec_dir = ensure_secure_dir(recordings_dir)
        ts = time.time() if now_ts is None else now_ts
        clean_id = utterance_id.strip()
        eff_id = clean_id if (clean_id and UTTERANCE_ID_RE.fullmatch(clean_id)) else generate_utterance_id(ts)
        uniq = f"{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}"
        tmp_in = rec_dir / f".rec-in-{uniq}.wav.tmp"
        _write_temp_0600(tmp_in, raw_wav_bytes)

        chosen_tmp: Path | None = None
        chosen_ext = ".wav"
        exe: str | None = None
        try:
            exe = resolve_ffmpeg_bin(ffmpeg_bin)
        except Exception:
            exe = None

        if exe is not None:
            transcode_dl = time.monotonic() + max(0.05, float(timeout_sec))
            for ext, fmt_args in (
                (".mp3", ("-f", "mp3", "-c:a", "libmp3lame", "-b:a", "64k")),
                (".m4a", ("-f", "ipod", "-c:a", "aac", "-b:a", "64k")),
            ):
                rem_tc = transcode_dl - time.monotonic()
                if rem_tc <= 0.0:
                    break
                tmp_out = rec_dir / f".rec-out-{uniq}{ext}"
                tmp_candidates.append(tmp_out)
                # Pre-create 0600 target before ffmpeg writes into it so encoded bytes are never world-readable
                _write_temp_0600(tmp_out, b"")
                rc, aborted = _run_ffmpeg_transcode(
                    [
                        exe,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        str(tmp_in),
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        *fmt_args,
                        str(tmp_out),
                    ],
                    timeout_sec=rem_tc,
                    stop_evt=stop_evt,
                    shutdown_grace_sec=shutdown_grace_sec,
                )
                if aborted:
                    break
                if rc == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                    chosen_tmp = tmp_out
                    chosen_ext = ext
                    break

        if chosen_tmp is None:
            tmp_wav = rec_dir / f".rec-out-{uniq}.wav.tmp"
            tmp_candidates.append(tmp_wav)
            _write_temp_0600(tmp_wav, raw_wav_bytes)
            chosen_tmp = tmp_wav
            chosen_ext = ".wav"

        os.chmod(chosen_tmp, 0o600)
        if now_ts is not None:
            os.utime(chosen_tmp, (ts, ts))
        final_path = rec_dir / f"{eff_id}{chosen_ext}"
        os.replace(chosen_tmp, final_path)
        prune_saved_recordings_dir(rec_dir, max_count=max_count, now_ts=ts)
        return final_path
    except Exception:
        return None
    finally:
        if tmp_in is not None:
            try:
                tmp_in.unlink(missing_ok=True)
            except OSError:
                pass
        for cand in tmp_candidates:
            try:
                cand.unlink(missing_ok=True)
            except OSError:
                pass


def _find_last_newline_tail_start(af: io.RawIOBase, end_pos: int, *, chunk_size: int = 65536) -> int:
    """Return the byte offset immediately after the last ``\\n`` before ``end_pos`` (or ``0``)."""
    pos = end_pos
    while pos > 0:
        read_start = max(0, pos - chunk_size)
        af.seek(read_start, os.SEEK_SET)
        chunk = af.read(pos - read_start)
        if not chunk:
            break
        nl_idx = chunk.rfind(b"\n")
        if nl_idx >= 0:
            return read_start + nl_idx + 1
        pos = read_start
    return 0


def _write_all_raw(af: io.RawIOBase, payload: bytes) -> None:
    view = memoryview(payload)
    written = 0
    total = len(payload)
    while written < total:
        n = af.write(view[written:])
        if not n:
            raise OSError("short write appending transcript record")
        written += n


def append_transcript_record(
    transcripts_dir: Path,
    record: Mapping[str, Any],
    *,
    now_ts: float | None = None,
) -> Path | None:
    """Safely append one UTF-8 JSONL transcript record to ``<transcripts_dir>/YYYY-MM.jsonl`` (0600)."""
    try:
        ensure_app_dir(transcripts_dir.parent, create=True)
        tdir = ensure_secure_dir(transcripts_dir)
        eff_ts = now_ts if now_ts is not None else parse_diag_ts(record.get("ts"))
        dt = (
            datetime.datetime.fromtimestamp(float(eff_ts), tz=datetime.timezone.utc).astimezone()
            if eff_ts is not None
            else datetime.datetime.now().astimezone()
        )
        month_path = tdir / f"{dt.strftime('%Y-%m')}.jsonl"
        lock_path = tdir / ".transcripts.lock"
        line_bytes = (
            json.dumps(dict(record), ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        with _TRANSCRIPT_WRITE_LOCK:
            with _zerokit_file_lock.acquire(lock_path, blocking=True, mode=0o600):
                try:
                    st_pre = os.lstat(month_path)
                    if _os_compat.is_reparse_link(st_pre) or not stat.S_ISREG(st_pre.st_mode):
                        return None
                except FileNotFoundError:
                    pass
                afd = os.open(
                    str(month_path),
                    os.O_CREAT | os.O_RDWR | nofollow | getattr(os, "O_BINARY", 0),
                    0o600,
                )
                with os.fdopen(afd, "r+b", buffering=0) as af:
                    _os_compat.fchmod_private(af.fileno(), 0o600, path=month_path)
                    end_pos = af.seek(0, os.SEEK_END)
                    safe_pos = end_pos
                    prefix = b""
                    if end_pos > 0:
                        af.seek(end_pos - 1, os.SEEK_SET)
                        if af.read(1) != b"\n":
                            tail_start = _find_last_newline_tail_start(af, end_pos)
                            af.seek(tail_start, os.SEEK_SET)
                            tail_bytes = af.read(end_pos - tail_start)
                            tail_valid = False
                            try:
                                parsed = json.loads(tail_bytes.decode("utf-8"))
                                tail_valid = isinstance(parsed, dict)
                            except (UnicodeDecodeError, ValueError):
                                tail_valid = False
                            if tail_valid:
                                prefix = b"\n"
                                safe_pos = end_pos
                                af.seek(safe_pos, os.SEEK_SET)
                            else:
                                safe_pos = tail_start
                                os.ftruncate(af.fileno(), safe_pos)
                                af.seek(safe_pos, os.SEEK_SET)
                        else:
                            af.seek(end_pos, os.SEEK_SET)
                    try:
                        _write_all_raw(af, prefix + line_bytes)
                    except Exception:
                        try:
                            os.ftruncate(af.fileno(), safe_pos)
                        except OSError:
                            pass
                        raise
                return month_path
    except Exception:
        return None


def run_utterance_archive(
    *,
    utterance_id: str,
    record_ts: float,
    ts_iso: str,
    mode: str,
    agent: str | None = None,
    agent_session_id: str | None = None,
    duration_sec: float,
    asr_provider: str,
    asr_model: str,
    refiner_provider: str | None,
    refiner_model: str | None,
    refiner_fallback: bool,
    draft: str | None,
    final: str,
    version: str | None = None,
    build_id: str | None = None,
    raw_wav_bytes: bytes | None = None,
    save_audio: bool = False,
    save_transcripts: bool = False,
    audio_max_count: int = 1000,
    audio_dir: Path | None = None,
    transcripts_dir: Path | None = None,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    stop_evt: threading.Event | None = None,
    shutdown_grace_sec: float = 1.5,
    transcode_timeout_sec: float = 15.0,
) -> tuple[Path | None, Path | None]:
    """Sequentially archive audio (if enabled) and then append the 16-field transcript record (if enabled)."""
    audio_path: Path | None = None
    transcript_path: Path | None = None
    audio_file: str | None = None
    if save_audio and raw_wav_bytes and audio_dir is not None:
        try:
            audio_path = archive_recording_audio(
                raw_wav_bytes,
                audio_dir,
                max_count=audio_max_count,
                ffmpeg_bin=ffmpeg_bin,
                now_ts=record_ts,
                timeout_sec=transcode_timeout_sec,
                utterance_id=utterance_id,
                stop_evt=stop_evt,
                shutdown_grace_sec=shutdown_grace_sec,
            )
            if audio_path is not None:
                audio_file = audio_path.name
        except Exception:
            audio_path = None
            audio_file = None
    if save_transcripts and transcripts_dir is not None:
        try:
            eff_ts_iso = ts_iso or format_local_iso_ts(record_ts)
            eff_version = __version__ if version is None else version
            if build_id is None:
                from .control_ipc import compute_package_build_id

                eff_build_id = compute_package_build_id()
            else:
                eff_build_id = build_id
            rec = {
                "id": utterance_id,
                "ts": eff_ts_iso,
                "mode": mode,
                "agent": agent,
                "agent_session_id": agent_session_id,
                "duration_sec": round(float(duration_sec), 2),
                "asr_provider": asr_provider,
                "asr_model": asr_model,
                "refiner_provider": refiner_provider,
                "refiner_model": refiner_model,
                "refiner_fallback": bool(refiner_fallback),
                "draft": draft,
                "final": final,
                "audio_file": audio_file,
                "version": eff_version,
                "build_id": eff_build_id,
            }
            transcript_path = append_transcript_record(
                transcripts_dir,
                rec,
                now_ts=record_ts,
            )
        except Exception:
            transcript_path = None
    return audio_path, transcript_path


def spawn_utterance_archive(**kwargs: Any) -> threading.Thread | None:
    """Spawn a single non-blocking daemon thread to run ordered audio + transcript archiving."""
    if not (kwargs.get("save_audio") or kwargs.get("save_transcripts")):
        return None
    try:
        th = threading.Thread(
            target=run_utterance_archive,
            kwargs=kwargs,
            name="avi-archive",
            daemon=True,
        )
        th.start()
        return th
    except Exception:
        return None


def spawn_recording_archive(
    raw_wav_bytes: bytes,
    recordings_dir: Path,
    *,
    max_count: int = 1000,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    now_ts: float | None = None,
    utterance_id: str = "",
) -> threading.Thread | None:
    """Spawn a non-blocking daemon thread to archive ``raw_wav_bytes``."""
    if not raw_wav_bytes:
        return None
    try:
        th = threading.Thread(
            target=archive_recording_audio,
            args=(raw_wav_bytes, recordings_dir),
            kwargs={
                "max_count": max_count,
                "ffmpeg_bin": ffmpeg_bin,
                "now_ts": now_ts,
                "utterance_id": utterance_id,
            },
            name="avi-rec-archive",
            daemon=True,
        )
        th.start()
        return th
    except Exception:
        return None


def wait_recording_archives(
    threads: Iterable[threading.Thread],
    *,
    timeout_sec: float | None = 4.0,
    deadline: float | None = None,
    abort_evt: threading.Event | None = None,
    cancel_token: Any = None,
) -> None:
    """Wait for pending background archive threads (bounded & interruptible by abort/cancel)."""

    def _aborted() -> bool:
        if abort_evt is not None and abort_evt.is_set():
            return True
        if cancel_token is not None:
            is_c = getattr(cancel_token, "is_cancelled", None)
            if callable(is_c) and is_c():
                return True
        return False

    if _aborted():
        return
    eff_deadline = (
        deadline
        if deadline is not None
        else ((time.monotonic() + max(0.0, float(timeout_sec))) if timeout_sec is not None else None)
    )
    interruptible = abort_evt is not None or cancel_token is not None
    cur = threading.current_thread()
    for th in list(threads):
        if th is cur or not th.is_alive():
            continue
        if _aborted():
            break
        if eff_deadline is None and not interruptible:
            try:
                th.join()
            except Exception:
                pass
            continue
        while th.is_alive():
            if _aborted():
                return
            if eff_deadline is None:
                wait_s = 0.05
            else:
                rem = eff_deadline - time.monotonic()
                if rem <= 0.0:
                    return
                wait_s = min(0.05, rem) if interruptible else rem
            try:
                th.join(timeout=wait_s)
            except Exception:
                break


DECODE_MAX_INPUT_BYTES = 4 * 1024 * 1024  # 4 MiB decoded audio payload cap
DECODE_MAX_DURATION_SEC = 60.0
DECODE_DEFAULT_TIMEOUT_SEC = 5.0
_DECODE_AUDIO_DEMUXERS: dict[str, str] = {
    "wav": "wav",
    "webm_opus": "webm",
    "mp4_aac": "mov",
    "ogg_opus": "ogg",
    "mp3": "mp3",
}
SUPPORTED_AUDIO_FORMATS: frozenset[str] = frozenset(_DECODE_AUDIO_DEMUXERS)
_SAFE_FFMPEG_ENV_KEYS: tuple[str, ...] = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "TZ",
    "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH",
)


def _try_fast_decode_wav_bounded(raw_bytes: bytes, max_pcm_bytes: int) -> bytes | None:
    """Fast-path canonical 16 kHz mono s16le WAV extraction with strict RIFF/fmt/data checks."""
    end = len(raw_bytes)
    if end < 44 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WAVE":
        raise AudioError("invalid WAV header", code="audio_decode_failed")
    riff_size = struct.unpack_from("<I", raw_bytes, 4)[0]
    is_streaming_riff = riff_size == 0xFFFFFFFF
    if is_streaming_riff:
        scan_end = end
    else:
        if riff_size < 4:
            raise AudioError("truncated or malformed WAV RIFF header", code="audio_decode_failed")
        scan_end = 8 + riff_size
        if scan_end > end:
            raise AudioError("truncated or malformed WAV RIFF header", code="audio_decode_failed")
        if scan_end < end:
            # Allow only a single RIFF even-alignment zero pad byte when riff_size is odd.
            if not ((riff_size & 1) and scan_end + 1 == end and raw_bytes[scan_end] == 0):
                raise AudioError("trailing bytes after WAV RIFF payload", code="audio_decode_failed")

    pos = 12
    fmt_seen = False
    fmt_canonical = False
    data_count = 0
    streaming_wav = is_streaming_riff
    pcm_span: tuple[int, int] | None = None
    while pos < scan_end:
        if pos + 8 > scan_end:
            raise AudioError("truncated trailing WAV chunk header", code="audio_decode_failed")
        chunk_id = raw_bytes[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", raw_bytes, pos + 4)[0]
        data_start = pos + 8
        if chunk_id == b"RIFF":
            raise AudioError("concatenated WAV RIFF payload is not supported", code="audio_decode_failed")
        if chunk_id == b"data" and chunk_size == 0xFFFFFFFF:
            if data_count > 0:
                raise AudioError("multiple WAV data chunks are not supported", code="audio_decode_failed")
            if data_start >= scan_end:
                raise AudioError("empty WAV audio payload", code="audio_decode_failed")
            data_count = 1
            streaming_wav = True
            pcm_span = (data_start, scan_end)
            break
        if chunk_size == 0xFFFFFFFF:
            raise AudioError("truncated or malformed WAV chunk", code="audio_decode_failed")
        data_end = data_start + chunk_size
        if data_end > scan_end:
            raise AudioError("truncated or malformed WAV chunk", code="audio_decode_failed")
        if chunk_id == b"fmt ":
            if fmt_seen:
                raise AudioError("duplicate WAV fmt chunk", code="audio_decode_failed")
            if chunk_size < 16:
                raise AudioError("truncated WAV fmt chunk", code="audio_decode_failed")
            w_fmt, n_ch, sr, _avg_bps, block_align, bits = struct.unpack_from("<HHIIHH", raw_bytes, data_start)
            fmt_seen = True
            if w_fmt == 1:
                if n_ch == 0 or sr == 0 or bits not in (8, 16, 24, 32) or block_align != n_ch * (bits // 8):
                    raise AudioError("invalid WAV PCM format fields", code="audio_decode_failed")
                fmt_canonical = (
                    n_ch == TARGET_CHANNELS
                    and sr == TARGET_SAMPLE_RATE
                    and bits == TARGET_SAMPLE_WIDTH * 8
                    and block_align == TARGET_CHANNELS * TARGET_SAMPLE_WIDTH
                )
            elif n_ch == 0 or sr == 0:
                raise AudioError("invalid WAV format fields", code="audio_decode_failed")
        elif chunk_id == b"data":
            data_count += 1
            if data_count > 1:
                raise AudioError("multiple WAV data chunks are not supported", code="audio_decode_failed")
            pcm_span = (data_start, data_end)
        pad = chunk_size & 1
        pos = (data_end + 1) if (pad and data_end < scan_end) else data_end

    if not fmt_seen or pcm_span is None:
        raise AudioError("missing WAV fmt or data chunk", code="audio_decode_failed")
    pcm_start, pcm_end = pcm_span
    pcm_len = pcm_end - pcm_start
    if pcm_len == 0:
        raise AudioError("empty WAV audio payload", code="audio_decode_failed")
    if streaming_wav or not fmt_canonical:
        return None  # Valid streaming, non-PCM, or non-canonical WAV; decode via bounded ffmpeg
    if pcm_len % TARGET_SAMPLE_WIDTH != 0:
        raise AudioError("unaligned WAV PCM sample data", code="audio_decode_failed")
    if pcm_len > max_pcm_bytes:
        raise AudioError("decoded audio exceeds duration limit", code="audio_too_long")
    return pack_pcm16_mono_wav(raw_bytes[pcm_start:pcm_end], sample_rate=TARGET_SAMPLE_RATE)


def _run_bounded_ffmpeg_decode(
    exe: str,
    *,
    whitelist: str,
    input_args: Sequence[str],
    filter_args: tuple[str, ...] = (),
    max_pcm_bytes: int,
    step_deadline: float,
    safe_env: Mapping[str, str],
    stdin_bytes: bytes | None = None,
    pass_fds: tuple[int, ...] = (),
    eff_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> bytes | None:
    """Run bounded ffmpeg decoding into 16k mono s16le PCM; returns None on decode error."""
    if eff_cancelled is not None and eff_cancelled():
        raise OperationCancelled("cancelled")
    if step_deadline - clock_fn() <= 0.0:
        raise AudioError("audio decode timed out", code="timeout")
    cmd = [
        exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-err_detect", "explode",
        "-protocol_whitelist", whitelist, *input_args,
        "-map", "0:a:0", "-vn", "-sn", "-dn",
        *filter_args,
        "-ac", str(TARGET_CHANNELS), "-ar", str(TARGET_SAMPLE_RATE),
        "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
    ]
    try:
        res = _run_bounded_ffmpeg_pipe(
            cmd, safe_env=safe_env, deadline=step_deadline, stdin_bytes=stdin_bytes,
            max_stdout_bytes=max_pcm_bytes, check_stderr=True, pass_fds=pass_fds,
            thread_prefix="avi-dec", eff_cancelled=eff_cancelled,
            cancel_token=cancel_token, clock_fn=clock_fn,
        )
    except FileNotFoundError:
        raise AudioError("ffmpeg binary not found", code="ffmpeg_unavailable") from None
    except OSError as exc:
        raise AudioError(f"failed to start ffmpeg: {exc}", code="audio_decode_failed") from None

    if eff_cancelled is not None and eff_cancelled():
        raise OperationCancelled("cancelled")
    if res.too_long:
        raise AudioError("decoded audio exceeds duration limit", code="audio_too_long")
    if res.timed_out:
        raise AudioError("audio decode timed out", code="timeout")
    if not res.stdin_ok or res.stdout_err or res.stderr_err or res.stderr_has_error or res.returncode != 0:
        return None
    pcm = b"".join(res.stdout_chunks)
    if not pcm or len(pcm) % TARGET_SAMPLE_WIDTH != 0:
        return None
    return pcm


def _remove_private_temp_dir(
    tmp_dir: str,
    tmp_path: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> OSError | None:
    """Remove a private temporary audio file and directory with bounded retries for transient locks."""
    last_err: OSError | None = None
    for attempt in range(5):
        last_err = None
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            except PermissionError as exc:
                last_err = exc
            except OSError as exc:
                last_err = exc
        if last_err is None:
            try:
                os.rmdir(tmp_dir)
                return None
            except FileNotFoundError:
                return None
            except PermissionError as exc:
                last_err = exc
            except OSError as exc:
                last_err = exc
        if attempt < 4:
            sleep_fn(0.02 * (attempt + 1))
    return last_err


def _decode_mp4_via_seekable_temp(
    exe: str,
    raw_bytes: bytes,
    *,
    max_pcm_bytes: int,
    step_deadline: float,
    safe_env: Mapping[str, str],
    eff_cancelled: Callable[[], bool] | None,
    cancel_token: CancelToken | None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bytes | None:
    """Seekable temp-file fallback when mp4_aac pipe decoding fails or returns empty PCM (e.g. non-faststart MP4)."""
    common_kw: dict[str, Any] = {
        "max_pcm_bytes": max_pcm_bytes,
        "step_deadline": step_deadline,
        "safe_env": safe_env,
        "eff_cancelled": eff_cancelled,
        "cancel_token": cancel_token,
        "clock_fn": clock_fn,
    }
    if os.name == "posix":
        try:
            with tempfile.TemporaryFile() as tf:
                tf.write(raw_bytes)
                tf.flush()
                tf.seek(0)
                fd = tf.fileno()
                pcm = _run_bounded_ffmpeg_decode(
                    exe, whitelist="pipe,fd", input_args=("-fd", str(fd), "-f", "mov", "-i", "fd:"),
                    pass_fds=(fd,), **common_kw,
                )
                if pcm is not None:
                    return pcm
                dev_fd_path = f"/dev/fd/{fd}"
                if os.path.exists(dev_fd_path) and step_deadline - clock_fn() > 0.05:
                    tf.seek(0)
                    return _run_bounded_ffmpeg_decode(
                        exe, whitelist="pipe,file", input_args=("-f", "mov", "-i", dev_fd_path),
                        pass_fds=(fd,), **common_kw,
                    )
                return None
        except OSError:
            raise AudioError("failed to prepare temporary audio file", code="audio_decode_failed") from None

    try:
        tmp_dir = tempfile.mkdtemp(prefix="avi-mp4-")
    except OSError:
        raise AudioError("failed to prepare temporary audio file", code="audio_decode_failed") from None
    tmp_path = os.path.join(tmp_dir, "input.mp4")
    cleanup_err: OSError | None = None
    pcm_out: bytes | None = None
    try:
        try:
            _os_compat.chmod_private(tmp_dir, 0o700, is_dir=True)
            with open(tmp_path, "wb") as ntf:
                ntf.write(raw_bytes)
                ntf.flush()
            _os_compat.chmod_private(tmp_path, 0o600, is_dir=False)
        except OSError:
            raise AudioError("failed to prepare temporary audio file", code="audio_decode_failed") from None
        pcm_out = _run_bounded_ffmpeg_decode(
            exe, whitelist="pipe,file", input_args=("-f", "mov", "-i", tmp_path), **common_kw
        )
    finally:
        cleanup_err = _remove_private_temp_dir(tmp_dir, tmp_path, sleep_fn=sleep_fn)
    if cleanup_err is not None:
        raise AudioError("failed to clean up temporary audio file", code="audio_decode_failed") from None
    return pcm_out


def _validate_ogg_page_integrity(raw: bytes) -> bool:
    """Validate RFC 3533 sections 4 & 6 Ogg page boundaries, grouping, sequence continuity, and EOS closure.

    FFmpeg's Ogg demuxer strictly checks per-page CRC32 and header version (emitting
    stderr errors caught by ``check_stderr=True``), but silently returns rc=0 with dropped
    audio on truncated final pages, missing EOS pages, dropped middle pages (sequence
    gaps), trailing garbage / partial ``OggS`` bytes after EOS, reused bitstream serials
    across chained streams, or late BOS pages inserted after data pages.
    """
    n = len(raw)
    pos = 0
    pages = 0
    open_streams: dict[int, tuple[int, bool]] = {}
    # RFC 3533 §4: bitstream serial numbers must be unique within a physical bitstream, and
    # all BOS pages of a multiplexed group must precede any non-BOS page; a new group may
    # start only after every open logical stream has closed with EOS.
    seen_serials: set[int] = set()
    accepting_bos = True
    while pos < n:
        if pos + 27 > n or raw[pos : pos + 4] != b"OggS":
            return False
        ver, htype, _gran, serial, seq, _crc, nseg = struct.unpack_from("<BBqIIIB", raw, pos + 4)
        if ver != 0 or (htype & ~0x07) != 0:
            return False
        seg_start = pos + 27
        seg_end = seg_start + nseg
        if seg_end > n:
            return False
        seg_table = raw[seg_start:seg_end]
        page_end = seg_end + sum(seg_table)
        if page_end > n:
            return False
        continued = bool(htype & 0x01)
        bos = bool(htype & 0x02)
        eos = bool(htype & 0x04)
        if bos:
            # ``accepting_bos`` and ``seen_serials`` enforce RFC 3533 §4 (BOS grouping and
            # physical-stream serial uniqueness). ``seq == 0`` is a deliberate complete-file
            # boundary constraint beyond RFC 3533 §6 to reject mid-stream slices whose
            # leading pages were dropped.
            if not accepting_bos or serial in seen_serials or seq != 0 or continued:
                return False
            seen_serials.add(serial)
        else:
            accepting_bos = False
            state = open_streams.get(serial)
            if state is None:
                return False
            expected_seq, expect_continued = state
            if seq != expected_seq or continued != expect_continued or (continued and nseg == 0):
                return False
        next_continued = bool(nseg > 0 and seg_table[-1] == 255)
        if eos:
            if next_continued:
                return False
            open_streams.pop(serial, None)
            if not open_streams:
                accepting_bos = True
        else:
            open_streams[serial] = ((seq + 1) & 0xFFFFFFFF, next_continued)
        pages += 1
        pos = page_end
    return pages > 0 and not open_streams


def decode_audio_bytes_to_wav(
    audio_bytes: bytes | bytearray | memoryview,
    audio_format: str,
    *,
    max_input_bytes: int = DECODE_MAX_INPUT_BYTES,
    max_duration_sec: float = DECODE_MAX_DURATION_SEC,
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    timeout_sec: float = DECODE_DEFAULT_TIMEOUT_SEC,
    deadline: float | None = None,
    env: Mapping[str, str] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cancel_token: CancelToken | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bytes:
    """Decode bounded audio bytes (wav/webm_opus/mp4_aac/ogg_opus/mp3) into canonical 16k mono PCM WAV."""
    eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
    if eff_cancelled is not None and eff_cancelled():
        raise OperationCancelled("cancelled")

    fmt = (audio_format or "").strip().lower()
    demuxer = _DECODE_AUDIO_DEMUXERS.get(fmt)
    if demuxer is None:
        raise AudioError(f"unsupported audio_format: {audio_format!r}", code="unsupported_audio_format")

    raw = bytes(audio_bytes)
    if not raw:
        raise AudioError("empty audio payload", code="audio_decode_failed")
    if len(raw) > max_input_bytes:
        raise AudioError("audio payload exceeds byte limit", code="payload_too_large")

    now = clock_fn()
    step_deadline = now + max(0.05, float(timeout_sec))
    if deadline is not None:
        if deadline <= now:
            raise AudioError("audio decode timed out", code="timeout")
        step_deadline = min(step_deadline, deadline)

    max_pcm_bytes = max(TARGET_SAMPLE_WIDTH, int(round(float(max_duration_sec) * TARGET_SAMPLE_RATE)) * TARGET_SAMPLE_WIDTH)
    if fmt == "wav":
        fast_wav = _try_fast_decode_wav_bounded(raw, max_pcm_bytes)
        if fast_wav is not None:
            if deadline is not None and clock_fn() >= deadline:
                raise AudioError("audio decode timed out", code="timeout")
            return fast_wav
    elif fmt == "ogg_opus" and not _validate_ogg_page_integrity(raw):
        raise AudioError(f"failed to decode {fmt} audio payload", code="audio_decode_failed")

    try:
        exe = resolve_ffmpeg_bin(ffmpeg_bin, env=env)
    except AudioError as exc:
        raise AudioError(str(exc), code="ffmpeg_unavailable") from None

    safe_env = _os_compat.filter_child_env(os.environ if env is None else env, allowed_keys=_SAFE_FFMPEG_ENV_KEYS)
    # Matroska/WebM blocks already frame complete single Opus packets; skipping AVCodecParser
    # avoids an FFmpeg 8.0.x opus_parser EOF-flush bug that emits a spurious stderr error
    # ("[opus @ ...] Error parsing Opus packet header.") on valid streams while keeping the
    # opus decoder's own per-packet validation and strict stderr rejection intact.
    input_args: tuple[str, ...] = (
        ("-fflags", "+noparse", "-f", demuxer, "-i", "pipe:0")
        if fmt == "webm_opus"
        else ("-f", demuxer, "-i", "pipe:0")
    )
    # Scope asetpts=N/SR/TB strictly to webm_opus: browser MediaRecorder WebM/Opus SimpleBlocks
    # can carry duplicate or slightly backwards relative timestamps, and single-track Opus
    # decodes at a fixed 48 kHz so the filtergraph never reconfigures. Formats such as MP3 can
    # change sample rate or channel layout mid-stream, which reinitializes the filtergraph and
    # resets N to 0 in asetpts, causing non-monotonic DTS errors on valid streams.
    filter_args: tuple[str, ...] = ("-af", "asetpts=N/SR/TB") if fmt == "webm_opus" else ()
    pcm = _run_bounded_ffmpeg_decode(
        exe, whitelist="pipe", input_args=input_args, filter_args=filter_args,
        max_pcm_bytes=max_pcm_bytes, step_deadline=step_deadline, safe_env=safe_env,
        stdin_bytes=raw, eff_cancelled=eff_cancelled, cancel_token=cancel_token,
        clock_fn=clock_fn,
    )
    if pcm is None and fmt == "mp4_aac":
        pcm = _decode_mp4_via_seekable_temp(
            exe, raw, max_pcm_bytes=max_pcm_bytes, step_deadline=step_deadline,
            safe_env=safe_env, eff_cancelled=eff_cancelled, cancel_token=cancel_token,
            clock_fn=clock_fn, sleep_fn=sleep_fn,
        )
    if not pcm:
        raise AudioError(f"failed to decode {fmt} audio payload", code="audio_decode_failed")
    return pack_pcm16_mono_wav(pcm, sample_rate=TARGET_SAMPLE_RATE)
