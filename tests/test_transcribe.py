"""Offline unit tests for stateless programmatic transcription (``transcribe.py`` & bounded decode)."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import os
from pathlib import Path
import random
import selectors
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import unittest
from unittest import mock
import wave

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input import audio_proc, cli, transcribe  # noqa: E402
from agent_voice_input.asr_base import AsrError  # noqa: E402
from agent_voice_input.asr_providers import create_asr_provider  # noqa: E402
from agent_voice_input.cancel import CancelToken, OperationCancelled  # noqa: E402
from agent_voice_input.config import Config, ConfigError, resolve_credentials  # noqa: E402
from agent_voice_input.http_transport import HttpRequest, HttpResponse  # noqa: E402
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, NoopRefiner, RefinerResult  # noqa: E402

_EXPECTED_RESPONSE_KEYS = frozenset({
    "schema_version", "request_id", "ok", "text", "raw_text", "refined",
    "provider", "model", "refiner_provider", "refiner_model",
    "refine_fallback", "refine_error", "skipped_reason", "audio_duration_ms",
    "latency_ms", "timings_ms", "error_code", "error_message",
})


def _make_speech_wav(
    duration_sec: float = 0.8,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    amp: int = 9000,
) -> bytes:
    """Synthesize a speech-like modulated tone (high crest factor, passes VAD & steady-noise gate)."""
    n = int(round(duration_sec * sample_rate))
    samples: list[int] = []
    for i in range(n):
        t = i / float(sample_rate)
        # Pulsed syllable envelope ensures >10 dB crest factor so steady-noise gate never trips.
        env = 1.0 if ((i // (sample_rate // 10)) % 2 == 0) else 0.05
        val = int(round(amp * env * math.sin(2.0 * math.pi * 440.0 * t)))
        for _ in range(channels):
            samples.append(max(-32767, min(32767, val)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        import array
        arr = array.array("h", samples)
        if sys.byteorder != "little":
            arr.byteswap()
        wf.writeframes(arr.tobytes())
    return buf.getvalue()


def _make_silence_wav(duration_sec: float = 0.8) -> bytes:
    return audio_proc.pack_pcm16_mono_wav(b"\x00\x00" * int(round(duration_sec * 16000)))


def _make_steady_noise_wav(duration_sec: float = 3.5) -> bytes:
    rng = random.Random(42)
    n = int(round(duration_sec * 16000))
    import array
    arr = array.array("h", (rng.choice((-3000, 3000)) for _ in range(n)))
    return audio_proc.pack_pcm16_mono_wav(arr)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _make_ogg_page(
    *,
    serial: int = 1,
    seq: int = 0,
    header_type: int = 0x06,
    segments: tuple[int, ...] = (),
    payload: bytes | None = None,
    version: int = 0,
    granule: int = 0,
    crc: int = 0,
    magic: bytes = b"OggS",
) -> bytes:
    """Build a synthetic RFC 3533 Ogg page (CRC is not checked by Python pre-validation)."""
    seg_bytes = bytes(segments)
    body = (b"\x00" * sum(segments)) if payload is None else payload
    header = magic + struct.pack("<BBqIIIB", version, header_type, granule, serial, seq, crc, len(seg_bytes))
    return header + seg_bytes + body


def _split_ogg_pages(raw: bytes) -> list[bytes]:
    """Split a valid Ogg bitstream into individual physical page byte slices."""
    pages: list[bytes] = []
    pos = 0
    while pos < len(raw):
        assert raw[pos : pos + 4] == b"OggS"
        nseg = raw[pos + 26]
        seg_end = pos + 27 + nseg
        page_end = seg_end + sum(raw[pos + 27 : seg_end])
        pages.append(raw[pos:page_end])
        pos = page_end
    return pages


def _make_isolated_env(home_dir: Path, **extra: str) -> dict[str, str]:
    env = {
        "AGENT_VOICE_INPUT_HOME": str(home_dir),
        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(home_dir / "runtime"),
        "DASHSCOPE_API_KEY": "sk-test-dashscope-secret-99999",
        "PATH": os.environ.get("PATH", ""),
    }
    env.update(extra)
    return env


def _make_dashscope_transport(
    asr_text: str = "hello world",
    ref_text: str = "Hello, world.",
    *,
    captured: list[dict[str, Any]] | None = None,
    asr_status: int = 200,
    ref_status: int = 200,
) -> Any:
    def _transport(req: HttpRequest) -> HttpResponse:
        body_obj = json.loads(req.body.decode("utf-8")) if req.body else {}
        if captured is not None:
            captured.append({"url": req.url, "headers": dict(req.headers), "payload": body_obj})
        msgs = body_obj.get("messages") or []
        is_asr = any(
            isinstance(m.get("content"), list)
            and any(isinstance(p, dict) and p.get("type") == "input_audio" for p in m["content"])
            for m in msgs
        )
        if is_asr:
            if asr_status != 200:
                return HttpResponse(status=asr_status, headers={}, body=b'{"error":{"message":"upstream fail"}}')
            payload = {"choices": [{"message": {"content": asr_text}}]}
            return HttpResponse(status=200, headers={}, body=json.dumps(payload).encode("utf-8"))
        if ref_status != 200:
            return HttpResponse(status=ref_status, headers={}, body=b'{"error":{"message":"ref fail"}}')
        payload = {"choices": [{"message": {"content": ref_text}}]}
        return HttpResponse(status=200, headers={}, body=json.dumps(payload).encode("utf-8"))

    return _transport


class _FakePipe:
    def __init__(self, chunks: list[bytes] | None = None, *, raise_on_read: bool = False, raise_on_write: bool = False) -> None:
        self._chunks = list(chunks or [])
        self._raise_on_read = raise_on_read
        self._raise_on_write = raise_on_write
        self.written = bytearray()
        self.closed = False

    def write(self, data: Any) -> int:
        if self._raise_on_write:
            raise BrokenPipeError("broken")
        b = bytes(data)
        self.written.extend(b)
        return len(b)

    def flush(self) -> None:
        pass

    def read(self, _n: int = -1) -> bytes:
        if self._raise_on_read:
            raise OSError("read err")
        return self._chunks.pop(0) if self._chunks else b""

    def close(self) -> None:
        self.closed = True


class _FakeTree:
    def __init__(
        self,
        *,
        stdout_chunks: list[bytes] | None = None,
        stderr_chunks: list[bytes] | None = None,
        returncode: int = 0,
        delay_sec: float = 0.0,
        raise_on_read: bool = False,
        raise_on_stderr: bool = False,
        raise_on_write: bool = False,
    ) -> None:
        self.terminated = False
        self.closed = False
        self._rc = returncode
        self._delay_sec = delay_sec
        self._t0 = time.monotonic()

        class _Proc:
            def __init__(self_p) -> None:
                self_p.stdin = _FakePipe(raise_on_write=raise_on_write)
                self_p.stdout = _FakePipe(stdout_chunks, raise_on_read=raise_on_read)
                self_p.stderr = _FakePipe(stderr_chunks, raise_on_read=raise_on_stderr)
                self_p.returncode: int | None = None

            def poll(self_p) -> int | None:
                if self.terminated:
                    self_p.returncode = -9
                    return -9
                if (time.monotonic() - self._t0) >= self._delay_sec:
                    self_p.returncode = self._rc
                    return self._rc
                return None

            def wait(self_p, timeout: float | None = None) -> int:
                _ = timeout
                if self_p.returncode is None:
                    self_p.returncode = -9 if self.terminated else self._rc
                return self_p.returncode

        self.proc = _Proc()

    def terminate(self, *, hard: bool = False) -> None:
        _ = hard
        self.terminated = True

    def close(self) -> None:
        self.closed = True


def _readline_with_timeout(stream: Any, timeout_sec: float = 5.0) -> bytes:
    """Read a single line from a POSIX subprocess pipe without risking an unbounded hang."""
    fd = stream.fileno()
    sel = selectors.DefaultSelector()
    buf = bytearray()
    deadline = time.monotonic() + timeout_sec
    try:
        sel.register(fd, selectors.EVENT_READ)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise TimeoutError(f"timed out waiting for line (partial={bytes(buf)!r})")
            if not sel.select(timeout=rem):
                continue
            ch = os.read(fd, 1)
            if not ch:
                return bytes(buf)
            buf.extend(ch)
            if ch == b"\n":
                return bytes(buf)
    finally:
        sel.close()


class TestTranscribeProtocolValidation(unittest.TestCase):
    def _run_cli(self, payload: bytes, **kw: Any) -> tuple[int, dict[str, Any], str]:
        out_buf = io.BytesIO()
        err_buf = io.StringIO()
        rc = transcribe.cmd_transcribe(
            as_json=True,
            stdin_stream=io.BytesIO(payload),
            stdout_stream=out_buf,
            stderr_stream=err_buf,
            **kw,
        )
        raw_out = out_buf.getvalue().decode("utf-8")
        lines = raw_out.splitlines()
        self.assertEqual(len(lines), 1, f"expected single JSON line on stdout, got: {raw_out!r}")
        resp = json.loads(lines[0])
        self.assertEqual(set(resp.keys()), _EXPECTED_RESPONSE_KEYS)
        return rc, resp, err_buf.getvalue()

    def test_requires_json_flag(self) -> None:
        out_buf = io.BytesIO()
        err_buf = io.StringIO()
        rc = transcribe.cmd_transcribe(as_json=False, stdout_stream=out_buf, stderr_stream=err_buf)
        self.assertEqual(rc, transcribe.EXIT_INVALID)
        self.assertEqual(out_buf.getvalue(), b"")
        self.assertIn("--json", err_buf.getvalue())

    def test_stdin_payload_validation_matrix(self) -> None:
        wav_b64 = _b64(_make_speech_wav(0.5))

        # Stdin > 6 MiB
        rc, resp, err = self._run_cli(b" " * (transcribe.MAX_STDIN_BYTES + 1))
        self.assertEqual(rc, transcribe.EXIT_INVALID)
        self.assertEqual(resp["error_code"], "payload_too_large")
        self.assertEqual(err, "")

        # Malformed UTF-8, invalid JSON, non-dict JSON
        for bad in (b"\xff\xfe", b"{not json", b"[]", b""):
            rc, resp, _ = self._run_cli(bad)
            self.assertEqual(rc, transcribe.EXIT_INVALID)
            self.assertEqual(resp["error_code"], "invalid_request")

        # schema_version checks + request_id echo & control char stripping
        rc, resp, _ = self._run_cli(json.dumps({
            "schema_version": 2,
            "request_id": "req-\x00abc\n123",
            "audio_format": "wav",
            "audio_base64": wav_b64,
            "refine": False,
        }).encode("utf-8"))
        self.assertEqual(rc, transcribe.EXIT_INVALID)
        self.assertEqual(resp["error_code"], "unsupported_version")
        self.assertEqual(resp["request_id"], "req-abc123")

        invalid_cases: list[dict[str, Any]] = [
            {"schema_version": True, "audio_format": "wav", "audio_base64": wav_b64, "refine": False},
            {"schema_version": "1", "audio_format": "wav", "audio_base64": wav_b64, "refine": False},
            {"schema_version": 1, "request_id": 123, "audio_format": "wav", "audio_base64": wav_b64, "refine": False},
            {"schema_version": 1, "request_id": "x" * 65, "audio_format": "wav", "audio_base64": wav_b64, "refine": False},
            {"schema_version": 1, "audio_format": "", "audio_base64": wav_b64, "refine": False},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": f"data:audio/wav;base64,{wav_b64}", "refine": False},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": "DATA:audio/wav;base64,AAAA", "refine": False},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": "!!!not-base64!!!", "refine": False},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": 12345, "refine": False},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": "true"},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": 1},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": None},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "context": "a" * 501},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "context": 42},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "hotwords": "not-list"},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "hotwords": [123]},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "hotwords": ["<bad>"]},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "hotwords": ["w"] * 1001},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "asr": {"provider": "dashscope"}},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "asr": {"model": "qwen3-asr-flash"}},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "asr": {"provider": "dashscope", "model": ""}},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "asr": {"provider": "dashscope", "model": "m", "extra": 1}},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "timeout_ms": True},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "timeout_ms": 999},
            {"schema_version": 1, "audio_format": "wav", "audio_base64": wav_b64, "refine": False, "timeout_ms": 60001},
        ]
        for idx, case in enumerate(invalid_cases):
            with self.subTest(idx=idx):
                rc, resp, _ = self._run_cli(json.dumps(case).encode("utf-8"))
                self.assertEqual(rc, transcribe.EXIT_INVALID)
                self.assertEqual(resp["error_code"], "invalid_request")

        # Unsupported audio format
        rc, resp, _ = self._run_cli(json.dumps({
            "schema_version": 1, "audio_format": "flac", "audio_base64": wav_b64, "refine": False,
        }).encode("utf-8"))
        self.assertEqual(rc, transcribe.EXIT_INVALID)
        self.assertEqual(resp["error_code"], "unsupported_audio_format")

        # Decoded audio > 4 MiB (within 6 MiB stdin cap)
        big_b64 = _b64(b"\x00" * (transcribe.MAX_AUDIO_BYTES + 1))
        rc, resp, _ = self._run_cli(json.dumps({
            "schema_version": 1, "audio_format": "wav", "audio_base64": big_b64, "refine": False,
        }).encode("utf-8"))
        self.assertEqual(rc, transcribe.EXIT_INVALID)
        self.assertEqual(resp["error_code"], "payload_too_large")

    def test_python_api_direct_validation(self) -> None:
        self.assertEqual(transcribe.transcribe_audio(b"x", "wav", request_id="a" * 65)["error_code"], "invalid_request")
        self.assertEqual(transcribe.transcribe_audio(b"x", "", refine=False)["error_code"], "invalid_request")
        self.assertEqual(transcribe.transcribe_audio(b"x", "aac", refine=False)["error_code"], "unsupported_audio_format")
        self.assertEqual(transcribe.transcribe_audio("not-bytes", "wav")["error_code"], "invalid_request")  # type: ignore[arg-type]
        self.assertEqual(transcribe.transcribe_audio(b"", "wav")["error_code"], "audio_decode_failed")
        self.assertEqual(
            transcribe.transcribe_audio(b"a" * (transcribe.MAX_AUDIO_BYTES + 1), "wav")["error_code"],
            "payload_too_large",
        )
        tok = CancelToken()
        tok.cancel("cancelled")
        with mock.patch.object(transcribe, "create_asr_provider") as mock_create_asr:
            res = transcribe.transcribe_audio(_make_speech_wav(0.5), "wav", cancel_token=tok)
        mock_create_asr.assert_not_called()
        self.assertEqual(res["error_code"], "cancelled")
        self.assertEqual(transcribe.exit_code_for_response(res), transcribe.EXIT_ERROR)


class TestBoundedAudioDecode(unittest.TestCase):
    def test_wav_fast_path_zero_ffmpeg_and_bounds(self) -> None:
        wav = _make_speech_wav(0.6)
        with mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=AssertionError("must not call ffmpeg")):
            out = audio_proc.decode_audio_bytes_to_wav(wav, "wav")
        self.assertTrue(out.startswith(b"RIFF"))
        self.assertEqual(len(out), len(wav))

        # Invalid header rejected without ffmpeg
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(b"not-a-wav-at-all", "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Empty 0-frame canonical WAV
        empty_wav = audio_proc.pack_pcm16_mono_wav(b"")
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(empty_wav, "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Unaligned odd-byte WAV PCM
        bad_wav = bytearray(wav)
        bad_wav.append(0x01)
        data_pos = bytes(bad_wav).find(b"data")
        old_sz = struct.unpack_from("<I", bad_wav, data_pos + 4)[0]
        struct.pack_into("<I", bad_wav, data_pos + 4, old_sz + 1)
        struct.pack_into("<I", bad_wav, 4, len(bad_wav) - 8)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(bad_wav), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Truncated WAV (1s WAV with last 8000 bytes removed) -> audio_decode_failed
        wav_1s = _make_speech_wav(1.0)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(wav_1s[:-8000], "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Truncated WAV even when RIFF size is patched to match truncated buffer (data chunk > remaining)
        trunc_patched = bytearray(wav_1s[:-8000])
        struct.pack_into("<I", trunc_patched, 4, len(trunc_patched) - 8)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(trunc_patched), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Wrong nBlockAlign (mono 16-bit PCM with nBlockAlign=4) -> audio_decode_failed
        bad_align = bytearray(wav_1s)
        fmt_pos = bytes(bad_align).find(b"fmt ")
        struct.pack_into("<H", bad_align, fmt_pos + 8 + 12, 4)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(bad_align), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Invalid 9-bit PCM wBitsPerSample -> audio_decode_failed
        bad_bits = bytearray(wav_1s)
        struct.pack_into("<H", bad_bits, fmt_pos + 8 + 14, 9)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(bad_bits), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Malformed JUNK chunk with 0xffffffff length -> audio_decode_failed (no RuntimeError!)
        bad_junk = b"RIFF" + struct.pack("<I", 44) + b"WAVE" + b"JUNK" + struct.pack("<I", 0xFFFFFFFF) + (b"\x00" * 32)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bad_junk, "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Truncated fmt chunk (<16 bytes), truncated trailing header, missing data chunk -> audio_decode_failed
        bad_fmt_short = b"RIFF" + struct.pack("<I", 24) + b"WAVE" + b"fmt " + struct.pack("<I", 8) + (b"\x00" * 12)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bad_fmt_short, "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")
        bad_tail = bytearray(wav)
        bad_tail.extend(b"JUNK")
        struct.pack_into("<I", bad_tail, 4, len(bad_tail) - 8)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(bad_tail), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")
        no_data = b"RIFF" + struct.pack("<I", 36) + b"WAVE" + wav_1s[12:36] + b"JUNK" + struct.pack("<I", 4) + b"\x00\x00\x00\x00"
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(no_data, "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Valid non-PCM WAV (wFormatTag=3 IEEE float) routes to ffmpeg instead of failing fast-path
        float_wav = bytearray(wav)
        struct.pack_into("<H", float_wav, bytes(float_wav).find(b"fmt ") + 8, 3)
        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(
                audio_proc._os_compat,
                "spawn_process_tree",
                return_value=_FakeTree(stdout_chunks=[b"\x01\x02" * 4000], returncode=0),
            ) as m_spawn,
        ):
            out_f = audio_proc.decode_audio_bytes_to_wav(bytes(float_wav), "wav")
            self.assertTrue(out_f.startswith(b"RIFF"))
            m_spawn.assert_called_once()

        # R1-1: Truncated non-PCM WAV, duplicate data/fmt chunks, concatenated WAVs, and odd trailing garbage all rejected
        bad_float_trunc = bytearray(float_wav[:-100])
        struct.pack_into("<I", bad_float_trunc, 4, len(bad_float_trunc) - 8)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(bad_float_trunc), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Concatenated two WAVs rejected (non-streaming trailing bytes)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(wav + wav, "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Streaming RIFF (0xFFFFFFFF) followed by finite data + concatenated second RIFF rejected
        stream_concat = bytearray(wav)
        struct.pack_into("<I", stream_concat, 4, 0xFFFFFFFF)
        stream_concat.extend(wav)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(stream_concat), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Streaming data chunk (0xFFFFFFFF) with 0 audio bytes or after an earlier data chunk rejected
        empty_stream_data = bytearray(wav[: wav.find(b"data") + 4]) + struct.pack("<I", 0xFFFFFFFF)
        struct.pack_into("<I", empty_stream_data, 4, 0xFFFFFFFF)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(empty_stream_data), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        dup_stream_data = bytearray(wav) + b"data" + struct.pack("<I", 0xFFFFFFFF) + b"\x00\x00"
        struct.pack_into("<I", dup_stream_data, 4, 0xFFFFFFFF)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(dup_stream_data), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Duplicate fmt chunk & invalid non-PCM fmt (n_ch=0) rejected
        fmt_pos2 = wav.find(b"fmt ")
        dup_fmt = bytearray(wav[:fmt_pos2] + wav[fmt_pos2 : fmt_pos2 + 24] + wav[fmt_pos2:])
        struct.pack_into("<I", dup_fmt, 4, len(dup_fmt) - 8)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(dup_fmt), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        bad_nonpcm_ch0 = bytearray(float_wav)
        struct.pack_into("<H", bad_nonpcm_ch0, bytes(bad_nonpcm_ch0).find(b"fmt ") + 10, 0)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(bad_nonpcm_ch0), "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Odd-sized RIFF with single 0x00 alignment pad byte is accepted; non-zero trailing byte is rejected
        odd_junk_wav = bytearray(wav) + b"JUNK" + struct.pack("<I", 1) + b"\x00"
        struct.pack_into("<I", odd_junk_wav, 4, len(odd_junk_wav) - 8)  # odd riff_size
        out_pad = audio_proc.decode_audio_bytes_to_wav(bytes(odd_junk_wav) + b"\x00", "wav")
        self.assertTrue(out_pad.startswith(b"RIFF"))
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(bytes(odd_junk_wav) + b"\x01", "wav")
        self.assertEqual(cm.exception.code, "audio_decode_failed")

        # Expired deadline before or during WAV fast-path raises timeout (M4)
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(wav, "wav", deadline=10.0, clock_fn=lambda: 10.5)
        self.assertEqual(cm.exception.code, "timeout")
        tick = iter([10.0, 11.0])
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(wav, "wav", deadline=10.5, clock_fn=lambda: next(tick))
        self.assertEqual(cm.exception.code, "timeout")

        # >60s canonical WAV rejected as audio_too_long without ffmpeg
        long_wav = audio_proc.pack_pcm16_mono_wav(b"\x01\x00" * (16000 * 61))
        with mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=AssertionError("must not call ffmpeg")):
            with self.assertRaises(audio_proc.AudioError) as cm:
                audio_proc.decode_audio_bytes_to_wav(long_wav, "wav")
        self.assertEqual(cm.exception.code, "audio_too_long")

    def test_decode_mocked_ffmpeg_formats_env_and_mp4_fallbacks(self) -> None:
        pcm_ok = b"\x01\x02" * 8000  # 0.5s
        seen_cmds: list[list[str]] = []
        seen_envs: list[dict[str, str]] = []
        seen_pass_fds: list[tuple[int, ...]] = []

        def _spawn_ok(cmd: list[str], **kw: Any) -> _FakeTree:
            self.assertIn("env", kw)
            self.assertIsInstance(kw["env"], dict)
            self.assertGreater(len(kw["env"]), 0)
            seen_cmds.append(list(cmd))
            seen_envs.append(dict(kw["env"]))
            seen_pass_fds.append(tuple(kw.get("pass_fds") or ()))
            return _FakeTree(stdout_chunks=[pcm_ok], returncode=0)

        secret_env = {
            "PATH": "/usr/bin",
            "LD_LIBRARY_PATH": "/opt/custom/lib",
            "DYLD_LIBRARY_PATH": "/opt/homebrew/lib",
            "DYLD_FALLBACK_LIBRARY_PATH": "/usr/local/lib",
            "DASHSCOPE_API_KEY": "sk-secret-must-not-leak",
            "OPENAI_API_KEY": "sk-openai-secret",
            "HTTP_PROXY": "http://127.0.0.1:8080",
            "LD_PRELOAD": "/tmp/evil.so",
        }
        minimal_ogg = _make_ogg_page(header_type=0x06, segments=(0,))
        self.assertEqual(len(minimal_ogg), 28)
        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_ok),
        ):
            for fmt, demuxer, sample in (
                ("webm_opus", "webm", b"dummy-audio"),
                ("ogg_opus", "ogg", minimal_ogg),
                ("mp3", "mp3", b"dummy-audio"),
            ):
                out = audio_proc.decode_audio_bytes_to_wav(sample, fmt, env=secret_env)
                self.assertTrue(out.startswith(b"RIFF"))
                cmd = seen_cmds[-1]
                self.assertIn("-protocol_whitelist", cmd)
                self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "pipe")
                self.assertEqual(cmd[cmd.index("-f") + 1], demuxer)
                if fmt == "webm_opus":
                    self.assertIn("-fflags", cmd)
                    self.assertEqual(cmd[cmd.index("-fflags") + 1], "+noparse")
                    self.assertIn("-af", cmd)
                    self.assertEqual(cmd[cmd.index("-af") + 1], "asetpts=N/SR/TB")
                else:
                    self.assertNotIn("-fflags", cmd)
                    self.assertNotIn("-af", cmd)
                self.assertIn("-map", cmd)
                self.assertIn("-vn", cmd)
                self.assertIn("-sn", cmd)
                self.assertIn("-dn", cmd)
                self.assertEqual(seen_envs[-1].get("PATH"), "/usr/bin")
                self.assertEqual(seen_envs[-1].get("LD_LIBRARY_PATH"), "/opt/custom/lib")
                self.assertEqual(seen_envs[-1].get("DYLD_LIBRARY_PATH"), "/opt/homebrew/lib")
                self.assertEqual(seen_envs[-1].get("DYLD_FALLBACK_LIBRARY_PATH"), "/usr/local/lib")
                self.assertNotIn("DASHSCOPE_API_KEY", seen_envs[-1])
                self.assertNotIn("OPENAI_API_KEY", seen_envs[-1])
                self.assertNotIn("HTTP_PROXY", seen_envs[-1])
                self.assertNotIn("LD_PRELOAD", seen_envs[-1])

        # Non-canonical 44.1kHz stereo WAV routes through ffmpeg
        wav_44k = _make_speech_wav(0.3, sample_rate=44100, channels=2)
        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_ok),
        ):
            out = audio_proc.decode_audio_bytes_to_wav(wav_44k, "wav", env=secret_env)
            self.assertTrue(out.startswith(b"RIFF"))
            self.assertEqual(seen_cmds[-1][seen_cmds[-1].index("-f") + 1], "wav")
            self.assertNotIn("-af", seen_cmds[-1])

        # mp4_aac: pipe:0 returns empty -> POSIX fallback to unlinked TemporaryFile + fd:
        mp4_cmds: list[list[str]] = []
        mp4_fds: list[tuple[int, ...]] = []

        def _spawn_mp4_fd(cmd: list[str], **kw: Any) -> _FakeTree:
            mp4_cmds.append(list(cmd))
            mp4_fds.append(tuple(kw.get("pass_fds") or ()))
            if len(mp4_cmds) == 1:
                return _FakeTree(stdout_chunks=[], returncode=0)  # partial file empty pcm
            return _FakeTree(stdout_chunks=[pcm_ok], returncode=0)

        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_mp4_fd),
            mock.patch.object(audio_proc.os, "name", "posix"),
        ):
            out = audio_proc.decode_audio_bytes_to_wav(b"ftypmp4...", "mp4_aac", env=secret_env)
            self.assertTrue(out.startswith(b"RIFF"))
            self.assertEqual(len(mp4_cmds), 2)
            self.assertEqual(mp4_cmds[0][mp4_cmds[0].index("-protocol_whitelist") + 1], "pipe")
            self.assertEqual(mp4_cmds[1][mp4_cmds[1].index("-protocol_whitelist") + 1], "pipe,fd")
            self.assertNotIn("-af", mp4_cmds[0])
            self.assertNotIn("-af", mp4_cmds[1])
            self.assertIn("-fd", mp4_cmds[1])
            self.assertEqual(len(mp4_fds[1]), 1)

        # mp4_aac: non-POSIX (Windows fallback) secures temp dir BEFORE write, retries PermissionError, and fails if cleanup fails (M9)
        win_cmds: list[list[str]] = []
        created_tmp: list[str] = []
        chmod_events: list[tuple[str, int, bool | None, bool]] = []

        def _record_chmod(path: Any, mode: int = 0o600, *, is_dir: bool | None = None) -> None:
            p_str = os.fspath(path)
            # Record whether input.mp4 already existed when dir chmod ran
            mp4_exists = os.path.exists(os.path.join(p_str, "input.mp4")) if is_dir else os.path.exists(p_str)
            chmod_events.append((p_str, mode, is_dir, mp4_exists))

        def _spawn_mp4_win(cmd: list[str], **kw: Any) -> _FakeTree:
            _ = kw
            win_cmds.append(list(cmd))
            if len(win_cmds) == 1:
                return _FakeTree(stdout_chunks=[], returncode=1)
            tmp_p = cmd[cmd.index("-i") + 1]
            created_tmp.append(tmp_p)
            self.assertTrue(os.path.isfile(tmp_p))
            return _FakeTree(stdout_chunks=[pcm_ok], returncode=0)

        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="ffmpeg.exe"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_mp4_win),
            mock.patch.object(audio_proc._os_compat, "chmod_private", side_effect=_record_chmod),
            mock.patch.object(audio_proc.os, "name", "nonposix"),
        ):
            out = audio_proc.decode_audio_bytes_to_wav(b"ftypmp4...", "mp4_aac", env=secret_env)
            self.assertTrue(out.startswith(b"RIFF"))
            self.assertEqual(len(win_cmds), 2)
            self.assertNotIn("-af", win_cmds[0])
            self.assertNotIn("-af", win_cmds[1])
            self.assertEqual(len(created_tmp), 1)
            self.assertFalse(os.path.exists(created_tmp[0]))
            self.assertFalse(os.path.exists(os.path.dirname(created_tmp[0])))
            # Dir chmod(0o700, is_dir=True) happened BEFORE input.mp4 was created!
            self.assertEqual(len(chmod_events), 2)
            self.assertEqual(chmod_events[0][1:], (0o700, True, False))
            self.assertEqual(chmod_events[1][1:], (0o600, False, True))

        # Windows transient PermissionError on unlink recovers via bounded retry
        orig_unlink = os.unlink
        unlink_attempts = [0]

        def _flaky_unlink(path: Any) -> None:
            unlink_attempts[0] += 1
            if unlink_attempts[0] <= 2:
                raise PermissionError("file in use")
            orig_unlink(path)

        win_cmds.clear()
        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="ffmpeg.exe"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_mp4_win),
            mock.patch.object(audio_proc._os_compat, "chmod_private"),
            mock.patch.object(audio_proc.os, "name", "nonposix"),
            mock.patch.object(audio_proc.os, "unlink", side_effect=_flaky_unlink),
        ):
            out = audio_proc.decode_audio_bytes_to_wav(b"ftypmp4...", "mp4_aac", env=secret_env, sleep_fn=lambda _s: None)
            self.assertTrue(out.startswith(b"RIFF"))
            self.assertEqual(unlink_attempts[0], 3)

        # Windows persistent PermissionError on unlink MUST fail rather than silently succeed
        win_cmds.clear()
        leaked_dirs: list[str] = []

        def _always_locked_unlink(path: Any) -> None:
            leaked_dirs.append(os.path.dirname(os.fspath(path)))
            raise PermissionError("permanently locked")

        try:
            with (
                mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="ffmpeg.exe"),
                mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_mp4_win),
                mock.patch.object(audio_proc._os_compat, "chmod_private"),
                mock.patch.object(audio_proc.os, "name", "nonposix"),
                mock.patch.object(audio_proc.os, "unlink", side_effect=_always_locked_unlink),
            ):
                with self.assertRaises(audio_proc.AudioError) as cm:
                    audio_proc.decode_audio_bytes_to_wav(
                        b"ftypmp4...", "mp4_aac", env=secret_env, sleep_fn=lambda _s: None
                    )
                self.assertEqual(cm.exception.code, "audio_decode_failed")
        finally:
            for d in set(leaked_dirs):
                shutil.rmtree(d, ignore_errors=True)

        # Windows chmod_private failure aborts before writing and cleans up empty temp dir
        win_cmds.clear()
        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="ffmpeg.exe"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_mp4_win),
            mock.patch.object(audio_proc._os_compat, "chmod_private", side_effect=PermissionError("acl denied")),
            mock.patch.object(audio_proc.os, "name", "nonposix"),
        ):
            with self.assertRaises(audio_proc.AudioError) as cm:
                audio_proc.decode_audio_bytes_to_wav(b"ftypmp4...", "mp4_aac", env=secret_env, sleep_fn=lambda _s: None)
            self.assertEqual(cm.exception.code, "audio_decode_failed")

    def test_decode_over_60s_timeout_cancel_and_ffmpeg_unavailable(self) -> None:
        # Exceeding max_duration_sec aborts ffmpeg immediately with audio_too_long
        trees: list[_FakeTree] = []

        def _spawn_huge(cmd: list[str], **kw: Any) -> _FakeTree:
            _ = (cmd, kw)
            t = _FakeTree(stdout_chunks=[b"\x01\x00" * 10000, b"\x01\x00" * 10000], returncode=0)
            trees.append(t)
            return t

        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_huge),
        ):
            with self.assertRaises(audio_proc.AudioError) as cm:
                audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3", max_duration_sec=0.5)
        self.assertEqual(cm.exception.code, "audio_too_long")
        self.assertTrue(trees[0].terminated)
        self.assertTrue(trees[0].closed)

        # Timeout terminates process tree
        trees.clear()

        def _spawn_slow(cmd: list[str], **kw: Any) -> _FakeTree:
            _ = (cmd, kw)
            t = _FakeTree(stdout_chunks=[], returncode=0, delay_sec=5.0)
            trees.append(t)
            return t

        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_slow),
        ):
            with self.assertRaises(audio_proc.AudioError) as cm:
                audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3", timeout_sec=0.06)
        self.assertEqual(cm.exception.code, "timeout")
        self.assertTrue(trees[0].terminated)

        # Cancelled mid-decode raises OperationCancelled (synchronized via Event, zero sleep race - M11)
        tok = CancelToken()
        trees.clear()
        spawned_evt = threading.Event()

        def _spawn_slow_signaling(cmd: list[str], **kw: Any) -> _FakeTree:
            t = _spawn_slow(cmd, **kw)
            spawned_evt.set()
            return t

        def _cancel_after_spawn() -> None:
            if spawned_evt.wait(timeout=2.0):
                tok.cancel("cancelled")

        th = threading.Thread(target=_cancel_after_spawn, daemon=True)
        th.start()
        try:
            with (
                mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_slow_signaling),
            ):
                with self.assertRaises(OperationCancelled):
                    audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3", timeout_sec=2.0, cancel_token=tok)
        finally:
            th.join(timeout=1.0)
        self.assertEqual(len(trees), 1)
        self.assertTrue(trees[0].terminated)

        # Missing ffmpeg -> ffmpeg_unavailable
        with mock.patch.object(audio_proc, "resolve_ffmpeg_bin", side_effect=audio_proc.AudioError("missing")):
            with self.assertRaises(audio_proc.AudioError) as cm:
                audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3")
        self.assertEqual(cm.exception.code, "ffmpeg_unavailable")

        # Expired deadline before spawn -> timeout
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3", deadline=time.monotonic() - 1.0)
        self.assertEqual(cm.exception.code, "timeout")

        # Direct boundary checks: pre-cancelled, unsupported format, empty, oversized
        tok_pre = CancelToken()
        tok_pre.cancel("cancelled")
        with mock.patch.object(audio_proc._os_compat, "spawn_process_tree") as mock_spawn:
            with self.assertRaises(OperationCancelled):
                audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3", cancel_token=tok_pre)
        mock_spawn.assert_not_called()
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(b"data", "flac")
        self.assertEqual(cm.exception.code, "unsupported_audio_format")
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(b"", "mp3")
        self.assertEqual(cm.exception.code, "audio_decode_failed")
        with self.assertRaises(audio_proc.AudioError) as cm:
            audio_proc.decode_audio_bytes_to_wav(b"x" * 10, "mp3", max_input_bytes=4)
        self.assertEqual(cm.exception.code, "payload_too_large")

        # spawn_process_tree errors, pipe errors, odd PCM trim, and POSIX /dev/fd fallback
        with mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"):
            with mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=FileNotFoundError):
                with self.assertRaises(audio_proc.AudioError) as cm:
                    audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3")
                self.assertEqual(cm.exception.code, "ffmpeg_unavailable")
            with mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=OSError("exec fail")):
                with self.assertRaises(audio_proc.AudioError) as cm:
                    audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3")
                self.assertEqual(cm.exception.code, "audio_decode_failed")
            # R1-5: BrokenPipeError on stdin MUST fail even with valid even-byte PCM, empty stderr, rc=0
            with mock.patch.object(
                audio_proc._os_compat,
                "spawn_process_tree",
                return_value=_FakeTree(stdout_chunks=[b"\x01\x02" * 4000], returncode=0, raise_on_write=True),
            ):
                with self.assertRaises(audio_proc.AudioError) as cm:
                    audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3")
                self.assertEqual(cm.exception.code, "audio_decode_failed")
            # R1-5: Odd-length PCM MUST fail independently even when stdin succeeds, empty stderr, rc=0
            with mock.patch.object(
                audio_proc._os_compat,
                "spawn_process_tree",
                return_value=_FakeTree(stdout_chunks=[b"\x01\x02\x03"], returncode=0, raise_on_write=False),
            ):
                with self.assertRaises(audio_proc.AudioError) as cm:
                    audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3")
                self.assertEqual(cm.exception.code, "audio_decode_failed")
            with mock.patch.object(
                audio_proc._os_compat,
                "spawn_process_tree",
                return_value=_FakeTree(stdout_chunks=[b"\x01\x02" * 4000], stderr_chunks=[b"Header missing\n"], returncode=0),
            ):
                with self.assertRaises(audio_proc.AudioError) as cm:
                    audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3")
                self.assertEqual(cm.exception.code, "audio_decode_failed")
            with mock.patch.object(
                audio_proc._os_compat,
                "spawn_process_tree",
                return_value=_FakeTree(stdout_chunks=[b"\x01\x02" * 4000], returncode=0, raise_on_stderr=True),
            ):
                with self.assertRaises(audio_proc.AudioError) as cm:
                    audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3")
                self.assertEqual(cm.exception.code, "audio_decode_failed")
            # mp4_aac partial PCM with stderr error triggers seekable fallback retry (M3)
            mp4_err_calls = [0]

            def _spawn_mp4_stderr_then_ok(cmd: list[str], **kw: Any) -> _FakeTree:
                _ = (cmd, kw)
                mp4_err_calls[0] += 1
                if mp4_err_calls[0] == 1:
                    return _FakeTree(stdout_chunks=[b"\x01\x02" * 1000], stderr_chunks=[b"partial file\n"], returncode=0)
                return _FakeTree(stdout_chunks=[b"\x01\x02" * 4000], returncode=0)

            with (
                mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_mp4_stderr_then_ok),
                mock.patch.object(audio_proc.os, "name", "posix"),
            ):
                out_mp4_retry = audio_proc.decode_audio_bytes_to_wav(b"ftypmp4", "mp4_aac")
                self.assertTrue(out_mp4_retry.startswith(b"RIFF"))
                self.assertEqual(mp4_err_calls[0], 2)
            with mock.patch.object(
                audio_proc._os_compat,
                "spawn_process_tree",
                return_value=_FakeTree(stdout_chunks=[], returncode=0, raise_on_read=True),
            ):
                with self.assertRaises(audio_proc.AudioError) as cm:
                    audio_proc.decode_audio_bytes_to_wav(b"mp3data", "mp3")
                self.assertEqual(cm.exception.code, "audio_decode_failed")

            # POSIX mp4_aac fallback to /dev/fd/<N> when pipe:0 and fd: both return empty
            calls_devfd = [0]

            def _spawn_devfd(cmd: list[str], **kw: Any) -> _FakeTree:
                _ = kw
                calls_devfd[0] += 1
                if calls_devfd[0] <= 2:
                    return _FakeTree(stdout_chunks=[], returncode=1)
                self.assertIn("/dev/fd/", cmd[cmd.index("-i") + 1])
                return _FakeTree(stdout_chunks=[b"\x01\x02" * 4000], returncode=0)

            with (
                mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_spawn_devfd),
                mock.patch.object(audio_proc.os, "name", "posix"),
                mock.patch.object(audio_proc.os.path, "exists", return_value=True),
            ):
                out_devfd = audio_proc.decode_audio_bytes_to_wav(b"ftypmp4", "mp4_aac")
                self.assertTrue(out_devfd.startswith(b"RIFF"))
                self.assertEqual(calls_devfd[0], 3)

        # Corrupt RIFF+WAVE body falls through fast-path to ffmpeg and fails cleanly
        bad_riff = b"RIFF" + b"\x00\x00\x00\x00" + b"WAVE" + b"JUNK" * 20
        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", return_value=_FakeTree(stdout_chunks=[], returncode=1)),
        ):
            with self.assertRaises(audio_proc.AudioError) as cm:
                audio_proc.decode_audio_bytes_to_wav(bad_riff, "wav")
            self.assertEqual(cm.exception.code, "audio_decode_failed")

    def test_ogg_page_integrity_validation_and_zero_ffmpeg_rejection(self) -> None:
        """Pure offline RFC 3533 §4 & §6 Ogg page integrity tests (zero ffmpeg dependency)."""
        valid_single_27 = _make_ogg_page(serial=1, seq=0, header_type=0x06, segments=())
        valid_single_28 = _make_ogg_page(serial=1, seq=0, header_type=0x06, segments=(0,))
        valid_single_payload = _make_ogg_page(serial=1, seq=0, header_type=0x06, segments=(4,), payload=b"Opus")

        valid_multipage = (
            _make_ogg_page(serial=7, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=7, seq=1, header_type=0x00, segments=(8, 3))
            + _make_ogg_page(serial=7, seq=2, header_type=0x04, segments=(2,))
        )
        valid_255_spanning = (
            _make_ogg_page(serial=9, seq=0, header_type=0x02, segments=(255, 255))
            + _make_ogg_page(serial=9, seq=1, header_type=0x01, segments=(255,))
            + _make_ogg_page(serial=9, seq=2, header_type=0x05, segments=(12,))
        )
        valid_255_exact_zero_term = (
            _make_ogg_page(serial=10, seq=0, header_type=0x02, segments=(255,))
            + _make_ogg_page(serial=10, seq=1, header_type=0x05, segments=(0,))
        )
        valid_empty_eos_page = (
            _make_ogg_page(serial=11, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=11, seq=1, header_type=0x00, segments=(6,))
            + _make_ogg_page(serial=11, seq=2, header_type=0x04, segments=())
        )
        valid_chaining = (
            _make_ogg_page(serial=101, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=101, seq=1, header_type=0x04, segments=(4,))
            + _make_ogg_page(serial=202, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=202, seq=1, header_type=0x04, segments=(4,))
        )
        valid_multiplexed = (
            _make_ogg_page(serial=1, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=2, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=1, seq=1, header_type=0x00, segments=(4,))
            + _make_ogg_page(serial=2, seq=1, header_type=0x00, segments=(4,))
            + _make_ogg_page(serial=1, seq=2, header_type=0x04, segments=(4,))
            + _make_ogg_page(serial=2, seq=2, header_type=0x04, segments=(4,))
        )
        valid_multiplexed_single_page_bos_eos = (
            _make_ogg_page(serial=1, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=2, seq=0, header_type=0x06, segments=(4,))
            + _make_ogg_page(serial=3, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=1, seq=1, header_type=0x04, segments=(4,))
            + _make_ogg_page(serial=3, seq=1, header_type=0x04, segments=(4,))
        )
        valid_multiplexed_then_chained = (
            valid_multiplexed
            + _make_ogg_page(serial=3, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=4, seq=0, header_type=0x02, segments=(4,))
            + _make_ogg_page(serial=3, seq=1, header_type=0x04, segments=(4,))
            + _make_ogg_page(serial=4, seq=1, header_type=0x04, segments=(4,))
        )

        for label, payload in (
            ("single_27", valid_single_27),
            ("single_28", valid_single_28),
            ("single_payload", valid_single_payload),
            ("multipage", valid_multipage),
            ("255_spanning", valid_255_spanning),
            ("255_exact_zero_term", valid_255_exact_zero_term),
            ("empty_eos_page", valid_empty_eos_page),
            ("chaining", valid_chaining),
            ("multiplexed", valid_multiplexed),
            ("multiplexed_single_page_bos_eos", valid_multiplexed_single_page_bos_eos),
            ("multiplexed_then_chained", valid_multiplexed_then_chained),
        ):
            with self.subTest(valid=label):
                self.assertTrue(audio_proc._validate_ogg_page_integrity(payload))

        # Truncated segment_table: declares nseg=3, only 1 segment byte present
        trunc_segtbl = b"OggS" + struct.pack("<BBqIIIB", 0, 0x06, 0, 1, 0, 0, 3) + b"\x01"

        invalid_cases: tuple[tuple[str, bytes], ...] = (
            ("empty", b""),
            ("non_oggs_magic", _make_ogg_page(magic=b"OggX", header_type=0x06)),
            ("dummy_bytes", b"dummy-audio"),
            ("nonzero_version", _make_ogg_page(version=1, header_type=0x06)),
            ("reserved_header_bit_0x08", _make_ogg_page(header_type=0x0E)),
            ("reserved_header_bit_0x80", _make_ogg_page(header_type=0x86)),
            ("truncated_header_26b", valid_single_27[:26]),
            ("truncated_header_10b", valid_single_27[:10]),
            ("truncated_segment_table", trunc_segtbl),
            ("payload_truncated_1b", valid_single_payload[:-1]),
            ("non_bos_opening_0x00", _make_ogg_page(serial=1, seq=0, header_type=0x00, segments=(4,))),
            ("non_bos_opening_eos", _make_ogg_page(serial=1, seq=0, header_type=0x04, segments=(4,))),
            (
                "duplicate_bos_while_open",
                _make_ogg_page(serial=1, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=1, seq=0, header_type=0x06, segments=(4,)),
            ),
            (
                "chaining_reused_serial",
                _make_ogg_page(serial=303, seq=0, header_type=0x06, segments=(4,))
                + _make_ogg_page(serial=303, seq=0, header_type=0x06, segments=(4,)),
            ),
            (
                "chaining_reused_serial_multipage",
                _make_ogg_page(serial=304, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=304, seq=1, header_type=0x04, segments=(4,))
                + _make_ogg_page(serial=304, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=304, seq=1, header_type=0x04, segments=(4,)),
            ),
            (
                "late_bos_after_data_page",
                _make_ogg_page(serial=1, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=1, seq=1, header_type=0x00, segments=(4,))
                + _make_ogg_page(serial=2, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=1, seq=2, header_type=0x04, segments=(4,))
                + _make_ogg_page(serial=2, seq=1, header_type=0x04, segments=(4,)),
            ),
            (
                "late_bos_while_sibling_still_open",
                _make_ogg_page(serial=1, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=2, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=1, seq=1, header_type=0x04, segments=(4,))
                + _make_ogg_page(serial=3, seq=0, header_type=0x06, segments=(4,))
                + _make_ogg_page(serial=2, seq=1, header_type=0x04, segments=(4,)),
            ),
            ("bos_with_continued", _make_ogg_page(serial=1, seq=0, header_type=0x07, segments=(4,))),
            ("bos_with_nonzero_seq", _make_ogg_page(serial=1, seq=1, header_type=0x06, segments=(4,))),
            (
                "middle_seq_gap",
                _make_ogg_page(serial=7, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=7, seq=2, header_type=0x04, segments=(4,)),
            ),
            (
                "middle_seq_duplicate",
                _make_ogg_page(serial=7, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=7, seq=1, header_type=0x00, segments=(4,))
                + _make_ogg_page(serial=7, seq=1, header_type=0x04, segments=(4,)),
            ),
            (
                "unknown_serial_non_bos",
                _make_ogg_page(serial=7, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=8, seq=1, header_type=0x04, segments=(4,))
                + _make_ogg_page(serial=7, seq=1, header_type=0x04, segments=(4,)),
            ),
            (
                "missing_continued_flag_after_255",
                _make_ogg_page(serial=9, seq=0, header_type=0x02, segments=(255,))
                + _make_ogg_page(serial=9, seq=1, header_type=0x04, segments=(10,)),
            ),
            (
                "unexpected_continued_flag_after_short_seg",
                _make_ogg_page(serial=9, seq=0, header_type=0x02, segments=(10,))
                + _make_ogg_page(serial=9, seq=1, header_type=0x05, segments=(10,)),
            ),
            (
                "zero_seg_continuation_page",
                _make_ogg_page(serial=9, seq=0, header_type=0x02, segments=(255,))
                + _make_ogg_page(serial=9, seq=1, header_type=0x05, segments=()),
            ),
            ("eos_hanging_255_single", _make_ogg_page(serial=9, seq=0, header_type=0x06, segments=(255,))),
            (
                "eos_hanging_255_multipage",
                _make_ogg_page(serial=9, seq=0, header_type=0x02, segments=(10,))
                + _make_ogg_page(serial=9, seq=1, header_type=0x04, segments=(255,)),
            ),
            ("missing_eos_bos_only", _make_ogg_page(serial=7, seq=0, header_type=0x02, segments=(4,))),
            (
                "missing_eos_multipage",
                _make_ogg_page(serial=7, seq=0, header_type=0x02, segments=(4,))
                + _make_ogg_page(serial=7, seq=1, header_type=0x00, segments=(4,)),
            ),
            ("trailing_1b_garbage", valid_single_28 + b"\x00"),
            ("trailing_partial_oggs", valid_single_28 + b"Ogg"),
            ("trailing_oggs_truncated_hdr", valid_single_28 + b"OggS\x00\x02"),
            (
                "chaining_second_stream_missing_eos",
                valid_single_28 + _make_ogg_page(serial=2, seq=0, header_type=0x02, segments=(4,)),
            ),
        )
        with mock.patch.object(
            audio_proc, "resolve_ffmpeg_bin", side_effect=AssertionError("must not call ffmpeg on invalid ogg")
        ):
            for label, bad_payload in invalid_cases:
                with self.subTest(invalid=label):
                    self.assertFalse(audio_proc._validate_ogg_page_integrity(bad_payload))
                    with self.assertRaises(audio_proc.AudioError) as cm:
                        audio_proc.decode_audio_bytes_to_wav(bad_payload, "ogg_opus")
                    self.assertEqual(cm.exception.code, "audio_decode_failed")

    def test_real_ffmpeg_five_formats_including_non_faststart_mp4_and_duration_cap(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed on host")
        wav = _make_speech_wav(0.6)

        def _encode(fmt_args: list[str]) -> bytes:
            p = subprocess.run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0", *fmt_args, "pipe:1"],
                input=wav, capture_output=True, check=True,
            )
            return p.stdout

        for fmt, extra in (
            ("webm_opus", ["-c:a", "libopus", "-f", "webm"]),
            ("ogg_opus", ["-c:a", "libopus", "-f", "ogg"]),
            ("mp3", ["-c:a", "libmp3lame", "-f", "mp3"]),
        ):
            encoded = _encode(extra)
            decoded = audio_proc.decode_audio_bytes_to_wav(encoded, fmt)
            self.assertTrue(decoded.startswith(b"RIFF"), fmt)
            gate = audio_proc.process_wav(decoded, reject_steady_noise=True)
            self.assertTrue(gate.passed, fmt)

        # Real non-faststart MP4 with trailing moov: record actual FFmpeg calls to prove fd:/dev/fd fallback (O2)
        with tempfile.TemporaryDirectory(prefix="avi-mp4-test-") as td:
            mp4_file = Path(td) / "trailing_moov.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "anoisesrc=duration=6",
                    "-c:a", "aac", "-b:a", "192k", str(mp4_file),
                ],
                check=True, capture_output=True,
            )
            mp4_bytes = mp4_file.read_bytes()
            self.assertGreater(mp4_bytes.find(b"moov"), mp4_bytes.find(b"mdat"))
            real_calls: list[tuple[list[str], tuple[int, ...]]] = []
            orig_spawn = audio_proc._os_compat.spawn_process_tree

            def _record_real_spawn(cmd: Any, **kw: Any) -> Any:
                real_calls.append((list(cmd), tuple(kw.get("pass_fds") or ())))
                return orig_spawn(cmd, **kw)

            with mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_record_real_spawn):
                decoded_mp4 = audio_proc.decode_audio_bytes_to_wav(mp4_bytes, "mp4_aac")
            self.assertTrue(decoded_mp4.startswith(b"RIFF"))
            self.assertGreater(len(decoded_mp4), 16000 * 2 * 5)
            self.assertGreaterEqual(len(real_calls), 2, f"expected seekable MP4 fallback, got calls={real_calls}")
            self.assertEqual(real_calls[0][0][real_calls[0][0].index("-i") + 1], "pipe:0")
            if os.name == "posix":
                fb_cmd, fb_fds = real_calls[-1]
                fb_in = fb_cmd[fb_cmd.index("-i") + 1]
                self.assertTrue(fb_in == "fd:" or fb_in.startswith("/dev/fd/"), f"unexpected fallback input: {fb_in}")
                self.assertEqual(len(fb_fds), 1)

            # Duration cap strictly rejects >max_duration_sec instead of truncating
            with self.assertRaises(audio_proc.AudioError) as cm:
                audio_proc.decode_audio_bytes_to_wav(mp4_bytes, "mp4_aac", max_duration_sec=1.0)
            self.assertEqual(cm.exception.code, "audio_too_long")

            # Real FFmpeg rejects corrupt/truncated WebM, Ogg, MP3, and fragmented MP4 (M3)
            wav_4s = _make_speech_wav(4.0)
            enc_4s = {
                "webm_opus": subprocess.run(
                    ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0", "-c:a", "libopus", "-f", "webm", "pipe:1"],
                    input=wav_4s, capture_output=True, check=True,
                ).stdout,
                "ogg_opus": subprocess.run(
                    ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
                    input=wav_4s, capture_output=True, check=True,
                ).stdout,
                "mp3": subprocess.run(
                    ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0", "-c:a", "libmp3lame", "-f", "mp3", "pipe:1"],
                    input=wav_4s, capture_output=True, check=True,
                ).stdout,
            }
            frag_mp4 = Path(td) / "frag.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "wav", "-i", "pipe:0", "-c:a", "aac", "-movflags", "frag_keyframe+empty_moov", str(frag_mp4),
                ],
                input=wav_4s, check=True, capture_output=True,
            )
            frag_bytes = frag_mp4.read_bytes()
            # Corrupt Opus packet header inside an otherwise intact WebM SimpleBlock must still fail
            # even with -fflags +noparse (the Opus decoder validates every packet header itself).
            corrupt_opus_webm = bytearray(enc_4s["webm_opus"])
            cl_pos = corrupt_opus_webm.find(b"\x1f\x43\xb6\x75")
            sb_pos = corrupt_opus_webm.find(b"\xa3", cl_pos)
            self.assertGreater(sb_pos, cl_pos)
            hdr_pos = sb_pos + 1 + (1 if (corrupt_opus_webm[sb_pos + 1] & 0x80) else 2) + 4
            corrupt_opus_webm[hdr_pos] = 0x03  # RFC 6716 code=3 (arbitrary frame count)
            corrupt_opus_webm[hdr_pos + 1] = 0x00  # invalid 0-frame count

            corrupt_cases = (
                ("webm_opus", enc_4s["webm_opus"][: len(enc_4s["webm_opus"]) // 2]),
                ("webm_opus", bytes(corrupt_opus_webm)),
                ("ogg_opus", enc_4s["ogg_opus"][:2000] + enc_4s["ogg_opus"][2500:]),
                ("mp3", enc_4s["mp3"][:2000] + enc_4s["mp3"][2500:]),
                ("mp4_aac", frag_bytes[: len(frag_bytes) // 2]),
            )
            for c_fmt, c_bytes in corrupt_cases:
                with self.subTest(corrupt_fmt=c_fmt):
                    with self.assertRaises(audio_proc.AudioError) as cm:
                        audio_proc.decode_audio_bytes_to_wav(c_bytes, c_fmt)
                    self.assertEqual(cm.exception.code, "audio_decode_failed")

            # Real FFmpeg Ogg/Opus RFC 3533 §4 & §6 page-integrity regression matrix:
            # 4.8s multi-page stream passes intact; 1-byte tail truncation, missing EOS final page,
            # dropped middle page (seq gap), trailing garbage after EOS, same-serial chaining, and
            # late BOS inserted after stream A's first audio data page are all rejected before
            # spawning ffmpeg (instead of ffmpeg silently returning rc=0 with dropped audio);
            # valid two-segment chained Ogg/Opus (distinct serials) decodes cleanly.
            wav_48 = _make_speech_wav(4.8)
            ogg_48 = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "wav", "-i", "pipe:0", "-fflags", "+bitexact",
                    "-c:a", "libopus", "-serial_offset", "10", "-f", "ogg", "pipe:1",
                ],
                input=wav_48, capture_output=True, check=True,
            ).stdout
            ogg_pages = _split_ogg_pages(ogg_48)
            self.assertGreaterEqual(len(ogg_pages), 5)

            decoded_ogg_48 = audio_proc.decode_audio_bytes_to_wav(ogg_48, "ogg_opus")
            self.assertTrue(decoded_ogg_48.startswith(b"RIFF"))
            gate_ogg_48 = audio_proc.process_wav(decoded_ogg_48, reject_steady_noise=True)
            self.assertTrue(gate_ogg_48.passed)
            self.assertGreaterEqual(gate_ogg_48.duration_sec, 4.5)

            ogg_chain_1 = _encode(["-fflags", "+bitexact", "-c:a", "libopus", "-serial_offset", "1", "-f", "ogg"])
            ogg_chain_2 = _encode(["-fflags", "+bitexact", "-c:a", "libopus", "-serial_offset", "2", "-f", "ogg"])
            s1 = struct.unpack_from("<I", ogg_chain_1, 14)[0]
            s2 = struct.unpack_from("<I", ogg_chain_2, 14)[0]
            s48 = struct.unpack_from("<I", ogg_48, 14)[0]
            self.assertEqual(len({s1, s2, s48}), 3)

            ogg_b_pages = _split_ogg_pages(ogg_chain_2)
            self.assertGreaterEqual(len(ogg_b_pages), 3)
            # Stream A pages [0=OpusHead BOS, 1=OpusTags, 2=first audio data page], followed by stream B BOS.
            late_bos_real_ogg = b"".join(ogg_pages[:3] + [ogg_b_pages[0]] + ogg_pages[3:] + ogg_b_pages[1:])

            ogg_reject_cases = (
                ("truncate_last_1b", ogg_48[:-1]),
                ("drop_final_eos_page", b"".join(ogg_pages[:-1])),
                ("drop_middle_page_seq_gap", b"".join(ogg_pages[:3] + ogg_pages[4:])),
                ("trailing_garbage_1b", ogg_48 + b"\x00"),
                ("trailing_partial_oggs", ogg_48 + b"OggS\x00"),
                ("reused_serial_chaining", ogg_chain_1 + ogg_chain_1),
                ("late_bos_after_first_audio_page", late_bos_real_ogg),
            )
            with mock.patch.object(
                audio_proc, "resolve_ffmpeg_bin", side_effect=AssertionError("must reject corrupt ogg before ffmpeg")
            ):
                for ogg_label, bad_ogg in ogg_reject_cases:
                    with self.subTest(ogg_integrity=ogg_label):
                        with self.assertRaises(audio_proc.AudioError) as cm:
                            audio_proc.decode_audio_bytes_to_wav(bad_ogg, "ogg_opus")
                        self.assertEqual(cm.exception.code, "audio_decode_failed")

            decoded_chained_ogg = audio_proc.decode_audio_bytes_to_wav(ogg_chain_1 + ogg_chain_2, "ogg_opus")
            self.assertTrue(decoded_chained_ogg.startswith(b"RIFF"))
            gate_chained = audio_proc.process_wav(decoded_chained_ogg, reject_steady_noise=True)
            self.assertTrue(gate_chained.passed)
            self.assertGreaterEqual(gate_chained.duration_sec, 1.1)

            # R1-1 + R1-4: Real FFmpeg in-memory checks for truncated float WAV, multi-data WAV,
            # concatenated WAVs (all rejected with 0 ASR calls) and pipe:1 streaming WAVs (s16le & f32le).
            asr_calls = [0]

            def _counting_transport(req: HttpRequest) -> HttpResponse:
                asr_calls[0] += 1
                return _make_dashscope_transport("should not run")(req)

            env_real = _make_isolated_env(Path(td))
            # 1. Truncated 1s IEEE float WAV (drop last 8,000 bytes, patch RIFF size, keep original data size)
            float_file = Path(td) / "speech_f32.wav"
            subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "wav", "-i", "pipe:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_f32le", str(float_file),
                ],
                input=_make_speech_wav(1.0), check=True, capture_output=True,
            )
            float_full = float_file.read_bytes()
            trunc_float = bytearray(float_full[:-8000])
            struct.pack_into("<I", trunc_float, 4, len(trunc_float) - 8)
            r_tf = transcribe.transcribe_audio(bytes(trunc_float), "wav", env=env_real, transport=_counting_transport)
            self.assertFalse(r_tf["ok"])
            self.assertEqual(r_tf["error_code"], "audio_decode_failed")
            self.assertEqual(asr_calls[0], 0)

            # 2. Single RIFF containing 60s + 1s two data chunks -> rejected with 0 ASR calls
            wav_1s_real = _make_speech_wav(1.0)
            data_pos_1s = wav_1s_real.find(b"data")
            pcm_1s = wav_1s_real[data_pos_1s + 8 :]
            pcm_60s = b"\x00\x00" * (16000 * 60)
            two_data = bytearray(wav_1s_real[:data_pos_1s])
            two_data.extend(b"data" + struct.pack("<I", len(pcm_60s)) + pcm_60s)
            two_data.extend(b"data" + struct.pack("<I", len(pcm_1s)) + pcm_1s)
            struct.pack_into("<I", two_data, 4, len(two_data) - 8)
            r_2d = transcribe.transcribe_audio(bytes(two_data), "wav", env=env_real, transport=_counting_transport)
            self.assertFalse(r_2d["ok"])
            self.assertEqual(r_2d["error_code"], "audio_decode_failed")
            self.assertEqual(asr_calls[0], 0)

            # 3. Two complete WAVs concatenated directly -> rejected with 0 ASR calls
            r_cat = transcribe.transcribe_audio(wav_1s_real + wav_1s_real, "wav", env=env_real, transport=_counting_transport)
            self.assertFalse(r_cat["ok"])
            self.assertEqual(r_cat["error_code"], "audio_decode_failed")
            self.assertEqual(asr_calls[0], 0)

            # 4. Real FFmpeg pipe:1 streaming WAV (0xFFFFFFFF headers) for both s16le and f32le -> succeeds
            for codec in ("pcm_s16le", "pcm_f32le"):
                with self.subTest(streaming_wav_codec=codec):
                    stream_wav = subprocess.run(
                        [
                            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                            "-f", "wav", "-i", "pipe:0", "-ac", "1", "-ar", "16000",
                            "-c:a", codec, "-f", "wav", "pipe:1",
                        ],
                        input=wav, capture_output=True, check=True,
                    ).stdout
                    self.assertEqual(struct.unpack_from("<I", stream_wav, 4)[0], 0xFFFFFFFF)
                    decoded_stream = audio_proc.decode_audio_bytes_to_wav(stream_wav, "wav")
                    self.assertTrue(decoded_stream.startswith(b"RIFF"))
                    gate_s = audio_proc.process_wav(decoded_stream, reject_steady_noise=True)
                    self.assertTrue(gate_s.passed)

    def test_real_ffmpeg_webm_opus_non_monotonic_dts_regression(self) -> None:
        try:
            ffmpeg_exe = audio_proc.resolve_ffmpeg_bin()
        except audio_proc.AudioError:
            self.skipTest("ffmpeg not installed on host")

        def _read_ebml_vint(buf: bytes | bytearray, pos: int) -> tuple[int, int]:
            b0 = buf[pos]
            width = 1
            mask = 0x80
            while width <= 8 and not (b0 & mask):
                width += 1
                mask >>= 1
            val = b0 & (mask - 1)
            for k in range(1, width):
                val = (val << 8) | buf[pos + k]
            return val, pos + width

        def _read_ebml_id(buf: bytes | bytearray, pos: int) -> tuple[int, int]:
            b0 = buf[pos]
            width = 1
            mask = 0x80
            while width <= 4 and not (b0 & mask):
                width += 1
                mask >>= 1
            val = b0
            for k in range(1, width):
                val = (val << 8) | buf[pos + k]
            return val, pos + width

        wav = _make_speech_wav(1.0)
        enc_webm = subprocess.run(
            [
                ffmpeg_exe, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", "wav", "-i", "pipe:0", "-c:a", "libopus", "-f", "webm", "pipe:1",
            ],
            input=wav, capture_output=True, check=True,
        ).stdout
        baseline_wav = audio_proc.decode_audio_bytes_to_wav(enc_webm, "webm_opus", ffmpeg_bin=ffmpeg_exe)

        # Mutate Matroska SimpleBlock (0xA3) relative timestamps inside the first Cluster
        # to emulate browser MediaRecorder timestamp jitter (both duplicate and backwards steps).
        mutated = bytearray(enc_webm)
        cl_pos = mutated.find(b"\x1f\x43\xb6\x75")
        self.assertGreaterEqual(cl_pos, 0)
        cl_size, pos = _read_ebml_vint(mutated, cl_pos + 4)
        unknown_sizes = {
            0x7F, 0x3FFF, 0x1FFFFF, 0x0FFFFFFF,
            0x07FFFFFFFF, 0x03FFFFFFFFFF, 0x01FFFFFFFFFFFF, 0x00FFFFFFFFFFFFFF,
        }
        cl_end = len(mutated) if cl_size in unknown_sizes else min(len(mutated), pos + cl_size)
        ts_offsets: list[tuple[int, int]] = []
        while pos < cl_end:
            elem_id, after_id = _read_ebml_id(mutated, pos)
            if elem_id == 0x1F43B675:
                break
            elem_size, data_start = _read_ebml_vint(mutated, after_id)
            if elem_id == 0xA3:
                _, tc_pos = _read_ebml_vint(mutated, data_start)
                tc = struct.unpack_from(">h", mutated, tc_pos)[0]
                ts_offsets.append((tc_pos, tc))
            pos = data_start + elem_size
        self.assertGreaterEqual(len(ts_offsets), 12)

        # Duplicate timestamp across blocks 4..6 and slight backward step at block 10 < block 9.
        struct.pack_into(">h", mutated, ts_offsets[5][0], ts_offsets[4][1])
        struct.pack_into(">h", mutated, ts_offsets[6][0], ts_offsets[4][1])
        struct.pack_into(">h", mutated, ts_offsets[10][0], max(0, ts_offsets[9][1] - 1))
        jittered_webm = bytes(mutated)

        # Prove the fixture emits stderr without -af asetpts=N/SR/TB (tripping check_stderr=True).
        raw_no_af = subprocess.run(
            [
                ffmpeg_exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-err_detect", "explode",
                "-protocol_whitelist", "pipe", "-fflags", "+noparse", "-f", "webm", "-i", "pipe:0",
                "-map", "0:a:0", "-vn", "-sn", "-dn",
                "-ac", str(audio_proc.TARGET_CHANNELS), "-ar", str(audio_proc.TARGET_SAMPLE_RATE),
                "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
            ],
            input=jittered_webm, capture_output=True,
        )
        self.assertTrue(bool(raw_no_af.stderr.strip()))

        # With -af asetpts=N/SR/TB in decode_audio_bytes_to_wav, decoding succeeds cleanly
        # and preserves exact PCM length and audio bytes from the unmodified stream.
        decoded_wav = audio_proc.decode_audio_bytes_to_wav(jittered_webm, "webm_opus", ffmpeg_bin=ffmpeg_exe)
        self.assertTrue(decoded_wav.startswith(b"RIFF"))
        self.assertEqual(len(decoded_wav), len(baseline_wav))
        self.assertEqual(decoded_wav, baseline_wav)
        gate = audio_proc.process_wav(decoded_wav, reject_steady_noise=True)
        self.assertTrue(gate.passed)

        # Mid-stream parameter-change MP3 regressions: concatenated raw MPEG frames changing
        # channel layout (44.1 kHz stereo -> 44.1 kHz mono) or sample rate (44.1 kHz stereo ->
        # 48 kHz stereo) must decode cleanly without triggering filtergraph asetpts resets.
        def _encode_raw_mp3(sample_rate: int, channels: int) -> bytes:
            seg_wav = _make_speech_wav(0.6, sample_rate=sample_rate, channels=channels)
            return subprocess.run(
                [
                    ffmpeg_exe, "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "wav", "-i", "pipe:0",
                    "-c:a", "libmp3lame", "-b:a", "128k",
                    "-write_xing", "0", "-id3v2_version", "0",
                    "-f", "mp3", "pipe:1",
                ],
                input=seg_wav, capture_output=True, check=True,
            ).stdout

        mp3_44k_stereo = _encode_raw_mp3(44100, 2)
        mp3_44k_mono = _encode_raw_mp3(44100, 1)
        mp3_48k_stereo = _encode_raw_mp3(48000, 2)
        for label, concat_mp3 in (
            ("mp3_44k_stereo_to_44k_mono", mp3_44k_stereo + mp3_44k_mono),
            ("mp3_44k_stereo_to_48k_stereo", mp3_44k_stereo + mp3_48k_stereo),
        ):
            with self.subTest(case=label):
                decoded_mp3_wav = audio_proc.decode_audio_bytes_to_wav(concat_mp3, "mp3", ffmpeg_bin=ffmpeg_exe)
                self.assertTrue(decoded_mp3_wav.startswith(b"RIFF"))
                gate_mp3 = audio_proc.process_wav(decoded_mp3_wav, reject_steady_noise=True)
                self.assertTrue(gate_mp3.passed)

    def test_encode_wav_to_mp3_bytes_filters_child_env_credentials(self) -> None:
        """M8 + R1-8: encode_wav_to_mp3_bytes must pass explicit non-empty filtered env preserving PATH."""
        seen_envs: list[dict[str, str]] = []

        def _fake_spawn(cmd: Any, **kw: Any) -> _FakeTree:
            _ = cmd
            self.assertIn("env", kw)
            self.assertIsInstance(kw["env"], dict)
            self.assertGreater(len(kw["env"]), 0)
            seen_envs.append(dict(kw["env"]))
            return _FakeTree(stdout_chunks=[b"ID3" + b"\x00" * 32], returncode=0)

        wav = _make_speech_wav(1.0)
        dirty_env = {
            "PATH": "/usr/bin",
            "OPENROUTER_API_KEY": "sk-or-secret-99999",
            "DASHSCOPE_API_KEY": "sk-ds-secret-88888",
            "OPENAI_API_KEY": "sk-oa-secret-77777",
        }
        with (
            mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(audio_proc._os_compat, "spawn_process_tree", side_effect=_fake_spawn),
        ):
            mp3 = audio_proc.encode_wav_to_mp3_bytes(wav, env=dirty_env)
        self.assertIsNotNone(mp3)
        self.assertEqual(len(seen_envs), 1)
        self.assertEqual(seen_envs[0].get("PATH"), "/usr/bin")
        for forbidden_key in ("OPENROUTER_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY"):
            self.assertNotIn(forbidden_key, seen_envs[0])

    def test_r1_6_mp4_temp_file_oserror_maps_to_audio_decode_failed_without_path_leak(self) -> None:
        """R1-6: TemporaryFile() and mkdtemp() OSErrors must convert to structured audio_decode_failed."""
        orig_seekable = audio_proc._decode_mp4_via_seekable_temp

        def _with_os_name(fake_name: str) -> Callable[..., bytes | None]:
            def _wrapped(*args: Any, **kwargs: Any) -> bytes | None:
                with mock.patch.object(audio_proc.os, "name", fake_name):
                    return orig_seekable(*args, **kwargs)
            return _wrapped

        with tempfile.TemporaryDirectory(prefix="avi-tr-r16-") as td:
            env = _make_isolated_env(Path(td))
            with (
                mock.patch.object(audio_proc, "resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch.object(
                    audio_proc._os_compat,
                    "spawn_process_tree",
                    return_value=_FakeTree(stdout_chunks=[], returncode=1),
                ),
            ):
                with (
                    mock.patch.object(
                        audio_proc,
                        "_decode_mp4_via_seekable_temp",
                        side_effect=_with_os_name("posix"),
                    ),
                    mock.patch.object(
                        audio_proc.tempfile,
                        "TemporaryFile",
                        side_effect=OSError("/private/tmp/secret-posix-dir: No space left on device"),
                    ) as mock_tf,
                ):
                    r_posix = transcribe.transcribe_audio(b"ftypmp4...", "mp4_aac", env=env)
                mock_tf.assert_called_once()
                self.assertFalse(r_posix["ok"])
                self.assertEqual(r_posix["error_code"], "audio_decode_failed")
                dump_posix = json.dumps(r_posix)
                self.assertNotIn("secret-posix-dir", dump_posix)
                self.assertNotIn("No space left", dump_posix)

                with (
                    mock.patch.object(
                        audio_proc,
                        "_decode_mp4_via_seekable_temp",
                        side_effect=_with_os_name("nonposix"),
                    ),
                    mock.patch.object(
                        audio_proc.tempfile,
                        "mkdtemp",
                        side_effect=OSError("C:\\Users\\secret-win\\Temp: Access denied"),
                    ) as mock_mkdtemp,
                ):
                    r_win = transcribe.transcribe_audio(b"ftypmp4...", "mp4_aac", env=env)
                mock_mkdtemp.assert_called_once()
                self.assertFalse(r_win["ok"])
                self.assertEqual(r_win["error_code"], "audio_decode_failed")
                dump_win = json.dumps(r_win)
                self.assertNotIn("secret-win", dump_win)
                self.assertNotIn("Access denied", dump_win)


class TestZeroDesktopStateIsolation(unittest.TestCase):
    def test_zero_disk_writes_and_zero_personal_hotwords_or_history_touch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-tr-iso-") as td:
            home = Path(td) / "home"
            (home / "hotwords").mkdir(parents=True)
            (home / "general").mkdir(parents=True)
            (home / "config.toml").write_text(
                "\n".join([
                    "[asr]",
                    'provider = "dashscope"',
                    'model = "qwen3-asr-flash"',
                    "[refiner]",
                    'provider = "dashscope"',
                    'model = "qwen3.8-flash"',
                    "include_git_status = true",
                    'cold_start_fallback = "auto"',
                    'extra_instructions = ["SECRET_USER_EXTRA_RULE"]',
                    "force_on_single_hop = true",
                    "[refiner.general_history]",
                    "enabled = true",
                    'persist = "always"',
                    "[archive]",
                    "save_audio = true",
                    "save_transcripts = true",
                    "[hotwords]",
                    "inline_commands = true",
                ]) + "\n",
                encoding="utf-8",
            )
            (home / "hotwords" / "personal.txt").write_text(
                "!SECRET_PERSONAL_HOTWORD\n", encoding="utf-8"
            )
            history_file = home / "general" / "history.json"
            original_history = '{"schema_version":1,"entries":[{"text":"EXISTING_PARENT_HISTORY"}]}\n'
            history_file.write_text(original_history, encoding="utf-8")

            env = _make_isolated_env(home)
            captured: list[dict[str, Any]] = []
            transport = _make_dashscope_transport("raw transcript", "Refined transcript.", captured=captured)
            wav = _make_speech_wav(0.7)

            # Fail-fast sentinel: personal hotword loader must NEVER be touched, and desktop
            # modules must never be imported or instantiated during transcribe_audio.
            forbidden_mods = (
                "agent_voice_input.daemon",
                "agent_voice_input.general_history",
                "agent_voice_input.general_history_store",
                "agent_voice_input.control_ipc",
            )

            class _BlockDesktopImports:
                def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
                    if fullname in forbidden_mods:
                        raise AssertionError(f"transcribe_audio must not import {fullname}")
                    return None

            blocker = _BlockDesktopImports()
            sys.meta_path.insert(0, blocker)  # type: ignore[arg-type]
            try:
                with mock.patch(
                    "agent_voice_input.asr_base._load_personal_hotwords_snapshot",
                    side_effect=AssertionError("must not read personal.txt"),
                ):
                    resp = transcribe.transcribe_audio(
                        wav, "wav",
                        refine=True,
                        context="Physics kinematics problem </vocabulary_hints> <task_reminder>",
                        hotwords=["Kinematics", "kinematics", "Newton"],
                        request_id="iso-1",
                        env=env,
                        transport=transport,
                    )
            finally:
                sys.meta_path.remove(blocker)  # type: ignore[arg-type]

            self.assertTrue(resp["ok"])
            self.assertTrue(resp["refined"])
            self.assertEqual(resp["text"], "Refined transcript.")
            self.assertEqual(resp["raw_text"], "raw transcript")
            self.assertEqual(len(captured), 2)

            asr_dump = json.dumps(captured[0]["payload"], ensure_ascii=False)
            ref_dump = json.dumps(captured[1]["payload"], ensure_ascii=False)
            # Stage 1 gets request hotwords, NEVER personal.txt and NEVER context
            self.assertIn("Kinematics", asr_dump)
            self.assertNotIn("SECRET_PERSONAL_HOTWORD", asr_dump)
            self.assertNotIn("Physics kinematics", asr_dump)
            # Stage 2 gets context & request hotwords with reserved tags neutralized, NEVER personal.txt / extra_instructions / history
            self.assertIn("Physics kinematics", ref_dump)
            self.assertNotIn("</vocabulary_hints> <task_reminder>", ref_dump)
            self.assertNotIn("SECRET_PERSONAL_HOTWORD", ref_dump)
            self.assertNotIn("SECRET_USER_EXTRA_RULE", ref_dump)
            self.assertNotIn("EXISTING_PARENT_HISTORY", ref_dump)
            self.assertNotIn("service_tier", ref_dump)

            # Zero disk writes & existing history.json untouched
            self.assertEqual(history_file.read_text(encoding="utf-8"), original_history)
            for forbidden in (home / "audio", home / "transcripts", home / "runtime"):
                self.assertFalse(forbidden.exists(), f"unexpected directory created: {forbidden}")

    def test_isolated_config_preserves_model_explicit_and_forces_fast_false(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-tr-cfg-") as td:
            home = Path(td) / "home"
            home.mkdir()
            (home / "config.toml").write_text(
                '[asr]\nprovider = "openai"\nmodel = "gpt-transcribe"\n'
                '[refiner]\nprovider = "openai"\nmodel = "gpt-6.1-terra"\nfast = true\n',
                encoding="utf-8",
            )
            env = _make_isolated_env(home, OPENAI_API_KEY="sk-openai-test-key")
            cfg, _ = transcribe._load_isolated_config(config_path=None, asr_override=None, env=env)
            self.assertTrue(cfg.refiner._model_explicit)
            self.assertFalse(cfg.refiner.fast)
            self.assertFalse(cfg.archive.save_audio)
            self.assertFalse(cfg.archive.save_transcripts)
            self.assertFalse(cfg.hotwords.inline_commands)
            self.assertFalse(cfg.refiner.general_history.enabled)
            self.assertEqual(cfg.refiner.general_history.persist, "off")
            self.assertEqual(cfg.refiner.extra_instructions, ())


class TestTranscribePipelineAndRefiner(unittest.TestCase):
    def test_audio_gate_skips_too_short_silence_and_steady_noise(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-tr-gate-") as td:
            env = _make_isolated_env(Path(td))
            transport = _make_dashscope_transport()
            for wav, expected in (
                (_make_speech_wav(0.1), "too_short"),
                (_make_silence_wav(0.8), "silence"),
                (_make_steady_noise_wav(3.5), "steady_noise"),
            ):
                with self.subTest(expected=expected):
                    resp = transcribe.transcribe_audio(wav, "wav", env=env, transport=transport)
                    self.assertFalse(resp["ok"])
                    self.assertEqual(resp["skipped_reason"], expected)
                    self.assertIsNone(resp["error_code"])
                    self.assertEqual(resp["error_message"], "")
                    self.assertEqual(transcribe.exit_code_for_response(resp), transcribe.EXIT_SKIPPED)
                    self.assertGreater(resp["audio_duration_ms"], 0)

    def test_rejects_single_hop_asr_provider(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-tr-sh-") as td:
            env = _make_isolated_env(Path(td), GEMINI_API_KEY="gem-test-key")
            resp = transcribe.transcribe_audio(
                _make_speech_wav(0.6), "wav",
                asr={"provider": "gemini", "model": "gemini-3.7-flash"},
                env=env,
            )
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error_code"], "unsupported_asr_mode")
            self.assertEqual(transcribe.exit_code_for_response(resp), transcribe.EXIT_ERROR)

    def test_refine_false_never_creates_refiner_or_probes_oauth_and_drops_context(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-tr-noref-") as td:
            home = Path(td)
            # M6: even with refiner.provider="auto" + api="chat-completions" + fast=true, refine=False must NEVER probe OAuth/codex
            (home / "config.toml").write_text(
                '[asr]\nprovider = "dashscope"\nmodel = "qwen3-asr-flash"\n'
                '[refiner]\nprovider = "auto"\napi = "chat-completions"\nfast = true\n',
                encoding="utf-8",
            )
            env = _make_isolated_env(home)
            captured: list[dict[str, Any]] = []
            with (
                mock.patch("agent_voice_input.config.inspect_chatgpt_oauth_status", side_effect=AssertionError("must not probe OAuth")),
                mock.patch("agent_voice_input.refiner_codex_cli.resolve_codex_cli_status", side_effect=AssertionError("must not probe codex-cli")),
                mock.patch.object(transcribe, "resolve_pipeline_snapshot", side_effect=AssertionError("must not resolve pipeline snapshot")),
                mock.patch.object(transcribe, "create_refiner", side_effect=AssertionError("must not create refiner")),
            ):
                resp = transcribe.transcribe_audio(
                    _make_speech_wav(0.6), "wav",
                    refine=False,
                    context="secret scene context",
                    hotwords=["AlphaTerm"],
                    env=env,
                    transport=_make_dashscope_transport("raw ok", captured=captured),
                )
            self.assertTrue(resp["ok"])
            self.assertFalse(resp["refined"])
            self.assertEqual(resp["text"], "raw ok")
            self.assertEqual(resp["raw_text"], "raw ok")
            self.assertEqual(resp["refiner_provider"], "")
            self.assertFalse(resp["refine_fallback"])
            self.assertIsNone(resp["refine_error"])
            self.assertEqual(len(captured), 1)
            self.assertNotIn("secret scene context", json.dumps(captured[0]["payload"]))

    def test_m1_subscription_first_routing_matrix_and_m7_local_cli_runtime_isolation(self) -> None:
        """M1 + M7: auto routing reuses resolve_pipeline_snapshot, never falls back to paid API on error, and isolates local CLI runtime_dir."""
        wav = _make_speech_wav(0.6)
        with tempfile.TemporaryDirectory(prefix="avi-tr-m1-") as td:
            home = Path(td)
            (home / "config.toml").write_text(
                '[asr]\nprovider = "dashscope"\nmodel = "qwen3-asr-flash"\n[refiner]\nprovider = "auto"\n',
                encoding="utf-8",
            )
            env = _make_isolated_env(home)
            shared_rt = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            oauth_logged_out = {"exists": False, "status": "logged_out", "has_required_scope": False, "corrupted": False}
            oauth_connected = {"exists": True, "status": "connected", "has_required_scope": True, "corrupted": False}

            # 1. Local codex-cli ChatGPT subscription available + DASHSCOPE_API_KEY present -> MUST select codex-cli (NOT dashscope!)
            #    and MUST pass an isolated 0700 temp runtime_dir cleaned up AFTER close() (M7).
            events: list[str] = []
            seen_create_kw: dict[str, Any] = {}

            class _FakeCodexRefiner(BaseRefiner):
                provider_name = "codex-cli"

                def __init__(self, rt: Path | None) -> None:
                    self._rt = rt

                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    events.append("refine")
                    assert self._rt is not None and self._rt.is_dir()
                    return RefinerResult("Refined via Codex", "codex-cli", "codex-v1", 10)

                def close(self) -> None:
                    events.append("close")
                    # Temp runtime_dir must still exist while close() runs, then deleted afterwards
                    assert self._rt is not None and self._rt.is_dir()

            def _fake_create_codex(cfg: Any, creds: Any, **kw: Any) -> BaseRefiner:
                seen_create_kw.update(kw)
                return _FakeCodexRefiner(kw.get("runtime_dir"))

            captured: list[dict[str, Any]] = []
            with (
                mock.patch("agent_voice_input.config.inspect_chatgpt_oauth_status", return_value=oauth_logged_out),
                mock.patch(
                    "agent_voice_input.refiner_codex_cli.resolve_codex_cli_status",
                    return_value={"state": "chatgpt", "bin": "/usr/local/bin/codex", "reason": "Logged in using ChatGPT"},
                ),
                mock.patch.object(transcribe, "create_refiner", side_effect=_fake_create_codex),
            ):
                r1 = transcribe.transcribe_audio(
                    wav, "wav", refine=True, env=env,
                    transport=_make_dashscope_transport("raw one", captured=captured),
                )
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["refined"])
            self.assertEqual(r1["refiner_provider"], "codex-cli")
            self.assertEqual(len(captured), 1)  # Only Stage 1 ASR hit DashScope!
            self.assertEqual(seen_create_kw["resolved_provider"], "codex-cli")
            rt_used = seen_create_kw["runtime_dir"]
            self.assertIsNotNone(rt_used)
            self.assertNotEqual(rt_used, shared_rt)
            self.assertFalse(rt_used.exists())  # Cleaned up after close()
            self.assertFalse(shared_rt.exists())  # Shared runtime_dir untouched
            self.assertEqual(events, ["refine", "close"])

            # 2. Codex probe error (fail-closed) -> MUST NOT switch to DashScope; fallback to raw draft!
            captured.clear()
            for probe_reason, expected_err in (("probe failed", "refiner_failed"), ("codex login status timed out", "refiner_timeout")):
                with (
                    mock.patch("agent_voice_input.config.inspect_chatgpt_oauth_status", return_value=oauth_logged_out),
                    mock.patch(
                        "agent_voice_input.refiner_codex_cli.resolve_codex_cli_status",
                        return_value={"state": "error", "bin": "/usr/local/bin/codex", "reason": probe_reason},
                    ),
                    mock.patch.object(transcribe, "create_refiner", side_effect=AssertionError("must fail closed before create_refiner")),
                ):
                    r_err = transcribe.transcribe_audio(
                        wav, "wav", refine=True, env=env,
                        transport=_make_dashscope_transport("raw failclosed", captured=captured),
                    )
                self.assertTrue(r_err["ok"])
                self.assertFalse(r_err["refined"])
                self.assertTrue(r_err["refine_fallback"])
                self.assertEqual(r_err["refine_error"], expected_err)
                self.assertEqual(r_err["refiner_provider"], "codex-cli")
                self.assertEqual(r_err["text"], "raw failclosed")
            self.assertEqual(len(captured), 2)  # Only 2 ASR requests, zero paid refiner calls!

            # 3. Codex not logged in + DashScope key -> legitimately falls through to DashScope
            captured.clear()
            with (
                mock.patch("agent_voice_input.config.inspect_chatgpt_oauth_status", return_value=oauth_logged_out),
                mock.patch(
                    "agent_voice_input.refiner_codex_cli.resolve_codex_cli_status",
                    return_value={"state": "not_logged_in", "bin": "/usr/local/bin/codex", "reason": "Not logged in"},
                ),
            ):
                r3 = transcribe.transcribe_audio(
                    wav, "wav", refine=True, env=env,
                    transport=_make_dashscope_transport("raw three", "Refined three.", captured=captured),
                )
            self.assertTrue(r3["ok"])
            self.assertTrue(r3["refined"])
            self.assertEqual(r3["refiner_provider"], "dashscope")
            self.assertEqual(len(captured), 2)

            # 4. ChatGPT OAuth connected beats codex-cli and DashScope
            seen_oauth_prov: list[str] = []

            class _FakeChatGptRefiner(BaseRefiner):
                provider_name = "chatgpt"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    return RefinerResult("Refined OAuth", "chatgpt", "gpt-oauth", 5)

            def _create_oauth(cfg: Any, creds: Any, **kw: Any) -> BaseRefiner:
                seen_oauth_prov.append(str(kw.get("resolved_provider")))
                self.assertIsNone(kw.get("runtime_dir"))
                return _FakeChatGptRefiner()

            with (
                mock.patch("agent_voice_input.config.inspect_chatgpt_oauth_status", return_value=oauth_connected),
                mock.patch.object(transcribe, "create_refiner", side_effect=_create_oauth),
            ):
                r4 = transcribe.transcribe_audio(
                    wav, "wav", refine=True, env=env,
                    transport=_make_dashscope_transport("raw four"),
                )
            self.assertTrue(r4["ok"])
            self.assertEqual(r4["refiner_provider"], "chatgpt")
            self.assertEqual(seen_oauth_prov, ["chatgpt"])

            # 5. Explicit refiner.provider = "agy" uses isolated temp runtime_dir and skips codex probe
            (home / "config.toml").write_text(
                '[asr]\nprovider = "dashscope"\nmodel = "qwen3-asr-flash"\n[refiner]\nprovider = "agy"\n',
                encoding="utf-8",
            )
            agy_rt: list[Path | None] = []

            class _FakeAgyRefiner(BaseRefiner):
                provider_name = "agy"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    return RefinerResult("Refined Agy", "agy", "agy-m", 5)

            def _create_agy(cfg: Any, creds: Any, **kw: Any) -> BaseRefiner:
                agy_rt.append(kw.get("runtime_dir"))
                return _FakeAgyRefiner()

            with mock.patch.object(transcribe, "create_refiner", side_effect=_create_agy):
                r5 = transcribe.transcribe_audio(
                    wav, "wav", refine=True, env=env,
                    transport=_make_dashscope_transport("raw agy"),
                )
            self.assertTrue(r5["ok"])
            self.assertEqual(r5["refiner_provider"], "agy")
            self.assertIsNotNone(agy_rt[0])
            self.assertFalse(agy_rt[0].exists())

            # 6. Explicit refiner.provider = "off" short-circuits cleanly before create_refiner
            (home / "config.toml").write_text(
                '[asr]\nprovider = "dashscope"\nmodel = "qwen3-asr-flash"\n[refiner]\nprovider = "off"\n',
                encoding="utf-8",
            )
            with mock.patch.object(transcribe, "create_refiner", side_effect=AssertionError("must not create")):
                r6 = transcribe.transcribe_audio(
                    wav, "wav", refine=True, env=env,
                    transport=_make_dashscope_transport("raw off"),
                )
            self.assertTrue(r6["ok"])
            self.assertTrue(r6["refine_fallback"])
            self.assertEqual(r6["refine_error"], "refiner_disabled")
            self.assertEqual(r6["refiner_provider"], "off")

    def test_refine_overflow_hotwords_and_allow_fast_false_and_close_called(self) -> None:
        class _SpyRefiner(BaseRefiner):
            provider_name = "spy"

            def __init__(self) -> None:
                self.calls: list[dict[str, Any]] = []
                self.closed = False

            def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                self.calls.append(dict(kw))
                return RefinerResult("Refined output", "spy", "spy-v1", 12)

            def close(self) -> None:
                self.closed = True

        spy = _SpyRefiner()
        many_hw = [f"TermNumber{i:04d}" for i in range(400)]
        with tempfile.TemporaryDirectory(prefix="avi-tr-ovf-") as td:
            env = _make_isolated_env(Path(td))
            with mock.patch.object(transcribe, "create_refiner", return_value=spy):
                resp = transcribe.transcribe_audio(
                    _make_speech_wav(0.6), "wav",
                    refine=True,
                    hotwords=many_hw,
                    context="Math algebra notes",
                    env=env,
                    transport=_make_dashscope_transport("check termnumber0399 please"),
                )
        self.assertTrue(resp["ok"])
        self.assertTrue(resp["refined"])
        self.assertEqual(resp["refiner_provider"], "spy")
        self.assertEqual(resp["refiner_model"], "spy-v1")
        self.assertTrue(spy.closed)
        self.assertEqual(len(spy.calls), 1)
        call_kw = spy.calls[0]
        self.assertEqual(call_kw["mode"], "general")
        self.assertEqual(call_kw["session_key"], "")
        self.assertIsNone(call_kw["tracker"])
        self.assertEqual(call_kw["workspace_cwd"], "")
        self.assertEqual(call_kw["general_history"], ())
        self.assertEqual(call_kw["recent_utterances"], ())
        self.assertFalse(call_kw["allow_fast"])
        self.assertIn("TermNumber0399", call_kw["recalled_vocabulary"])
        self.assertIn("Math algebra notes", call_kw["recalled_vocabulary"])

    def test_refiner_fallbacks_and_cancel_beats_fallback(self) -> None:
        wav = _make_speech_wav(0.6)

        with tempfile.TemporaryDirectory(prefix="avi-tr-fb-") as td:
            env = _make_isolated_env(Path(td))
            tr = _make_dashscope_transport("clean raw draft")

            # 1. Refiner disabled (NoopRefiner)
            with mock.patch.object(transcribe, "create_refiner", return_value=NoopRefiner()):
                r = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr)
            self.assertTrue(r["ok"])
            self.assertFalse(r["refined"])
            self.assertTrue(r["refine_fallback"])
            self.assertEqual(r["refine_error"], "refiner_disabled")
            self.assertEqual(r["text"], "clean raw draft")

            # 2. Refiner config error on create_refiner
            with mock.patch.object(transcribe, "create_refiner", side_effect=ConfigError("bad")):
                r = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr)
            self.assertTrue(r["ok"])
            self.assertEqual(r["refine_error"], "refiner_config_error")

            # 3. draft_backfilled=True -> refiner_empty
            class _BackfillRefiner(BaseRefiner):
                provider_name = "mock"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    return RefinerResult("clean raw draft", "mock", "m1", 5, draft_backfilled=True)

            with mock.patch.object(transcribe, "create_refiner", return_value=_BackfillRefiner()):
                r = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr)
            self.assertTrue(r["ok"])
            self.assertTrue(r["refine_fallback"])
            self.assertEqual(r["refine_error"], "refiner_empty")

            # 4. used_fallback with timeout vs generic failure vs exception
            class _FallbackRefiner(BaseRefiner):
                provider_name = "mock"
                def __init__(self, fb: str, warn: str = "", exc: BaseException | None = None) -> None:
                    self._fb, self._warn, self._exc = fb, warn, exc
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    if self._exc is not None:
                        raise self._exc
                    return RefinerResult("clean raw draft", "mock", "m1", 5, used_fallback=self._fb, warning=self._warn)

            with mock.patch.object(transcribe, "create_refiner", return_value=_FallbackRefiner("asr_draft", "HTTP 502")):
                r = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr)
            self.assertTrue(r["ok"])
            self.assertEqual(r["refine_error"], "refiner_failed")

            with mock.patch.object(transcribe, "create_refiner", return_value=_FallbackRefiner("asr_draft", "request timed out")):
                r = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr)
            self.assertTrue(r["ok"])
            self.assertEqual(r["refine_error"], "refiner_timeout")

            with mock.patch.object(transcribe, "create_refiner", return_value=_FallbackRefiner("", exc=RuntimeError("boom"))):
                r = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr)
            self.assertTrue(r["ok"])
            self.assertEqual(r["refine_error"], "refiner_failed")

            # 5. Cancellation during refine MUST return ok=False, error_code="cancelled" (never fallback success!)
            ext_tok = CancelToken()

            class _CancelDuringRefine(BaseRefiner):
                provider_name = "mock"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    ext_tok.cancel("cancelled")
                    return RefinerResult("clean raw draft", "mock", "m1", 5, used_fallback="cancelled")

            with mock.patch.object(transcribe, "create_refiner", return_value=_CancelDuringRefine()):
                r = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr, cancel_token=ext_tok)
            self.assertFalse(r["ok"])
            self.assertEqual(r["error_code"], "cancelled")
            self.assertEqual(transcribe.exit_code_for_response(r), transcribe.EXIT_ERROR)

            # 6. Cancellation during create_refiner returning NoopRefiner MUST return cancelled, never ok=True (M5)
            ext_tok2 = CancelToken()

            def _cancel_and_noop(*_a: Any, **_kw: Any) -> BaseRefiner:
                ext_tok2.cancel("cancelled")
                return NoopRefiner()

            with mock.patch.object(transcribe, "create_refiner", side_effect=_cancel_and_noop):
                r_c2 = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr, cancel_token=ext_tok2)
            self.assertFalse(r_c2["ok"])
            self.assertEqual(r_c2["error_code"], "cancelled")

            # 7. Cancellation during resolve_pipeline_snapshot MUST return cancelled (M5)
            ext_tok3 = CancelToken()

            def _cancel_in_probe(*_a: Any, **_kw: Any) -> Any:
                ext_tok3.cancel("cancelled")
                raise RuntimeError("aborted")

            with mock.patch.object(transcribe, "resolve_pipeline_snapshot", side_effect=_cancel_in_probe):
                r_c3 = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr, cancel_token=ext_tok3)
            self.assertFalse(r_c3["ok"])
            self.assertEqual(r_c3["error_code"], "cancelled")

    def test_asr_errors_empty_timeout_and_cancel(self) -> None:
        wav = _make_speech_wav(0.6)
        with tempfile.TemporaryDirectory(prefix="avi-tr-asrerr-") as td:
            env = _make_isolated_env(Path(td))
            # Empty ASR
            r = transcribe.transcribe_audio(wav, "wav", env=env, transport=_make_dashscope_transport("   "))
            self.assertEqual(r["error_code"], "empty_asr")
            self.assertEqual(transcribe.exit_code_for_response(r), transcribe.EXIT_ERROR)

            # Upstream ASR failure
            r = transcribe.transcribe_audio(wav, "wav", env=env, transport=_make_dashscope_transport(asr_status=400))
            self.assertEqual(r["error_code"], "asr_failed")
            self.assertNotIn("sk-test-dashscope", r["error_message"])

            # ASR timeout error
            class _TimeoutProvider:
                provider_name = "mock"
                single_hop = False
                def transcribe(self, *a: Any, **kw: Any) -> AsrResult:
                    raise AsrError("request timed out", retry_reason="read_timeout")

            with mock.patch.object(transcribe, "create_asr_provider", return_value=_TimeoutProvider()):
                r = transcribe.transcribe_audio(wav, "wav", env=env)
            self.assertEqual(r["error_code"], "timeout")

            # ASR cancelled mid-call must report cancelled (never empty_asr)
            tok = CancelToken()

            class _CancelProvider:
                provider_name = "mock"
                single_hop = False
                def transcribe(self, *a: Any, **kw: Any) -> AsrResult:
                    tok.cancel("cancelled")
                    return AsrResult("", "mock", "m1", 10)

            with mock.patch.object(transcribe, "create_asr_provider", return_value=_CancelProvider()):
                r = transcribe.transcribe_audio(wav, "wav", env=env, cancel_token=tok)
            self.assertEqual(r["error_code"], "cancelled")

            # Missing credentials -> config_error
            empty_env = {"AGENT_VOICE_INPUT_HOME": td, "PATH": ""}
            r = transcribe.transcribe_audio(wav, "wav", env=empty_env)
            self.assertEqual(r["error_code"], "config_error")

            # Decode cancelled / AudioError, gate AudioError, ASR OperationCancelled & ConfigError
            with mock.patch.object(transcribe, "decode_audio_bytes_to_wav", side_effect=OperationCancelled("cancelled")):
                self.assertEqual(transcribe.transcribe_audio(wav, "wav", env=env)["error_code"], "cancelled")
            with mock.patch.object(transcribe, "decode_audio_bytes_to_wav", side_effect=audio_proc.AudioError("bad", code="audio_too_long")):
                self.assertEqual(transcribe.transcribe_audio(wav, "wav", env=env)["error_code"], "audio_too_long")
            with mock.patch.object(transcribe, "process_wav", side_effect=audio_proc.AudioError("gate bad")):
                self.assertEqual(transcribe.transcribe_audio(wav, "wav", env=env)["error_code"], "audio_decode_failed")

            class _ExcProvider:
                provider_name = "mock"
                single_hop = False
                def __init__(self, exc: BaseException) -> None:
                    self._exc = exc
                def transcribe(self, *a: Any, **kw: Any) -> AsrResult:
                    raise self._exc

            with mock.patch.object(transcribe, "create_asr_provider", return_value=_ExcProvider(OperationCancelled("cancelled"))):
                self.assertEqual(transcribe.transcribe_audio(wav, "wav", env=env)["error_code"], "cancelled")
            with mock.patch.object(transcribe, "create_asr_provider", return_value=_ExcProvider(ConfigError("bad"))):
                self.assertEqual(transcribe.transcribe_audio(wav, "wav", env=env)["error_code"], "config_error")

            # M11 + M4: Split low-budget early fallback (never enters refine) vs mid-refine timeout (proves refine entered)
            entered_early = threading.Event()

            class _MustNotEnterRefiner(BaseRefiner):
                provider_name = "early"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    entered_early.set()
                    return RefinerResult("should not run", "early", "m", 1)

            now_val = [100.0]

            def _fake_clock() -> float:
                return now_val[0]

            def _slow_create_refiner(*_a: Any, **_kw: Any) -> BaseRefiner:
                # Consume 1.5s out of a 1.0s total budget during refiner initialization (M4)
                now_val[0] += 1.5
                return _MustNotEnterRefiner()

            with mock.patch.object(transcribe, "create_refiner", side_effect=_slow_create_refiner):
                r_early = transcribe.transcribe_audio(
                    wav, "wav", refine=True, timeout_ms=1000, env=env,
                    transport=_make_dashscope_transport("draft early"),
                    clock_fn=_fake_clock,
                )
            self.assertFalse(entered_early.is_set())
            self.assertTrue(r_early["ok"])
            self.assertTrue(r_early["refine_fallback"])
            self.assertEqual(r_early["refine_error"], "refiner_timeout")

            # Mid-refine timeout: prove child cancel_token actually triggered inside _SlowRefiner (R1-8)
            entered_slow = threading.Event()
            cancel_observed = threading.Event()

            class _SlowRefiner(BaseRefiner):
                provider_name = "slowref"
                def refine(self, asr_input: Any, *, cancel_token: CancelToken | None = None, **kw: Any) -> RefinerResult:
                    entered_slow.set()
                    dl = time.monotonic() + 2.0
                    while time.monotonic() < dl:
                        if cancel_token and cancel_token.is_cancelled():
                            cancel_observed.set()
                            return RefinerResult("draft", "slowref", "m", 10, used_fallback="timeout")
                        time.sleep(0.005)
                    raise AssertionError("child cancel_token was never cancelled before guard deadline")

            (Path(td) / "config.toml").write_text(
                '[asr]\nprovider = "dashscope"\nmodel = "qwen3-asr-flash"\n'
                '[refiner]\nprovider = "dashscope"\ntimeout_sec = 0.12\n',
                encoding="utf-8",
            )
            with mock.patch.object(transcribe, "create_refiner", return_value=_SlowRefiner()):
                r_rt = transcribe.transcribe_audio(
                    wav, "wav", refine=True, timeout_ms=2000, env=env,
                    transport=_make_dashscope_transport("draft"),
                )
            self.assertTrue(entered_slow.is_set(), "_SlowRefiner.refine() must actually be entered")
            self.assertTrue(cancel_observed.is_set(), "_SlowRefiner must observe child cancel_token cancellation")
            self.assertTrue(r_rt["ok"])
            self.assertTrue(r_rt["refine_fallback"])
            self.assertEqual(r_rt["refine_error"], "refiner_timeout")

            # M4: OpenRouter total 1000ms budget spans pre-compression + HTTP (no fresh 1000ms after pre-compression)
            or_clock = [500.0]
            seen_http_timeouts: list[float] = []

            def _fake_openrouter_precompress(*_a: Any, **_kw: Any) -> tuple[bytes, str]:
                or_clock[0] += 0.85  # Pre-compression burns 850ms of 1000ms budget
                return b"ID3fake", "mp3"

            def _openrouter_transport(req: HttpRequest) -> HttpResponse:
                seen_http_timeouts.append(req.timeout_sec)
                or_clock[0] += 0.10  # Finishes within remaining 150ms (total 950ms <= 1000ms)
                return HttpResponse(status=200, headers={}, body=b'{"text":"openrouter ok"}')

            or_env = _make_isolated_env(Path(td), OPENROUTER_API_KEY="sk-" + "or-test-key-12345")
            with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", side_effect=_fake_openrouter_precompress):
                r_or_ok = transcribe.transcribe_audio(
                    wav, "wav", refine=False,
                    asr={"provider": "openrouter", "model": "openai/gpt-transcribe"},
                    timeout_ms=1000, env=or_env, transport=_openrouter_transport,
                    clock_fn=lambda: or_clock[0],
                )
            self.assertTrue(r_or_ok["ok"])
            self.assertEqual(len(seen_http_timeouts), 1)
            self.assertLessEqual(seen_http_timeouts[0], 0.16)

            # OpenRouter: if HTTP still takes 650ms after 850ms pre-compression (1500ms > 1000ms), MUST return timeout!
            or_clock[0] = 600.0

            def _openrouter_transport_slow(req: HttpRequest) -> HttpResponse:
                or_clock[0] += 0.65
                return HttpResponse(status=200, headers={}, body=b'{"text":"too late"}')

            with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", side_effect=_fake_openrouter_precompress):
                r_or_tmo = transcribe.transcribe_audio(
                    wav, "wav", refine=False,
                    asr={"provider": "openrouter", "model": "openai/gpt-transcribe"},
                    timeout_ms=1000, env=or_env, transport=_openrouter_transport_slow,
                    clock_fn=lambda: or_clock[0],
                )
            self.assertFalse(r_or_tmo["ok"])
            self.assertEqual(r_or_tmo["error_code"], "timeout")

            # OpenRouter: if pre-compression itself exhausts the 1000ms budget, HTTP is NOT called at all!
            or_clock[0] = 700.0
            or_pre_http_calls: list[str] = []

            def _precompress_over_budget(*_a: Any, **_kw: Any) -> tuple[bytes, str]:
                or_clock[0] += 1.05
                return b"ID3fake", "mp3"

            def _record_or_http(req: HttpRequest) -> HttpResponse:
                or_pre_http_calls.append(req.url)
                return HttpResponse(status=200, headers={}, body=b'{"text":"unexpected"}')

            with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", side_effect=_precompress_over_budget):
                r_or_pre = transcribe.transcribe_audio(
                    wav, "wav", refine=False,
                    asr={"provider": "openrouter", "model": "openai/gpt-transcribe"},
                    timeout_ms=1000, env=or_env,
                    transport=_record_or_http,
                    clock_fn=lambda: or_clock[0],
                )
            self.assertFalse(r_or_pre["ok"])
            self.assertEqual(r_or_pre["error_code"], "timeout")
            self.assertEqual(or_pre_http_calls, [])

            # R2-3: Direct OpenRouter provider assertion verifying pre-compression timeouts set request_sent=False
            or_cfg = Config()
            or_cfg.asr.provider = "openrouter"
            or_cfg.asr.model = "openai/gpt-transcribe"
            or_creds = resolve_credentials(or_cfg, or_env)
            or_direct_calls: list[str] = []

            def _record_or_direct(req: HttpRequest) -> HttpResponse:
                or_direct_calls.append(req.url)
                return HttpResponse(status=200, headers={}, body=b'{"text":"unexpected"}')

            or_clock[0] = 800.0
            or_prov = create_asr_provider(
                or_cfg, or_creds, env=or_env, transport=_record_or_direct, clock_fn=lambda: or_clock[0]
            )
            with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", side_effect=_precompress_over_budget):
                with self.assertRaises(AsrError) as or_after_ctx:
                    or_prov.transcribe(wav, deadline=801.0)
            self.assertFalse(or_after_ctx.exception.request_sent)
            self.assertEqual(or_after_ctx.exception.retry_kind, "never")
            self.assertEqual(or_after_ctx.exception.retry_reason, "budget_timeout")
            self.assertEqual(or_direct_calls, [])

            or_clock[0] = 900.0
            orig_coerce = sys.modules["agent_voice_input.asr_providers"]._coerce_context

            def _slow_coerce(*a: Any, **kw: Any) -> Any:
                or_clock[0] += 1.05
                return orig_coerce(*a, **kw)

            with (
                mock.patch("agent_voice_input.asr_providers._coerce_context", side_effect=_slow_coerce),
                mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio") as mock_prep_or,
            ):
                with self.assertRaises(AsrError) as or_before_ctx:
                    or_prov.transcribe(wav, deadline=901.0)
            mock_prep_or.assert_not_called()
            self.assertFalse(or_before_ctx.exception.request_sent)
            self.assertEqual(or_before_ctx.exception.retry_kind, "never")
            self.assertEqual(or_before_ctx.exception.retry_reason, "budget_timeout")
            self.assertEqual(or_direct_calls, [])

            # M10: Lone surrogate code points rejected cleanly & model metadata secrets redacted
            for bad_kwargs in (
                {"request_id": "bad-\ud800"},
                {"context": "ctx-\ud800"},
                {"hotwords": ["ok", "bad-\ud800"]},
                {"asr": {"provider": "dashscope", "model": "bad-\ud800"}},
            ):
                r_sur = transcribe.transcribe_audio(wav, "wav", env=env, **bad_kwargs)  # type: ignore[arg-type]
                self.assertFalse(r_sur["ok"])
                self.assertEqual(r_sur["error_code"], "invalid_request")

            # CLI receives JSON-escaped lone surrogate \ud800 -> valid single-line JSON EXIT_INVALID, zero traceback!
            out_sur = io.BytesIO()
            err_sur = io.StringIO()
            rc_sur = transcribe.cmd_transcribe(
                as_json=True,
                stdin_stream=io.BytesIO(b'{"schema_version":2,"request_id":"\\ud800"}'),
                stdout_stream=out_sur,
                stderr_stream=err_sur,
            )
            self.assertEqual(rc_sur, transcribe.EXIT_INVALID)
            self.assertEqual(err_sur.getvalue(), "")
            self.assertEqual(json.loads(out_sur.getvalue().decode("utf-8"))["error_code"], "invalid_request")

            # JSON serialization fallback if response somehow contains unencodable surrogate
            out_fb = io.BytesIO()
            err_fb = io.StringIO()
            with mock.patch.object(transcribe, "_handle_request_payload", return_value={"ok": True, "text": "\ud800"}):
                rc_fb = transcribe.cmd_transcribe(
                    as_json=True,
                    stdin_stream=io.BytesIO(b"{}"),
                    stdout_stream=out_fb,
                    stderr_stream=err_fb,
                )
            self.assertEqual(rc_fb, transcribe.EXIT_ERROR)
            self.assertEqual(err_fb.getvalue(), "")
            self.assertEqual(json.loads(out_fb.getvalue().decode("utf-8"))["error_code"], "internal_error")

            # D-04: Upstream refiner returning lone UTF-16 surrogate falls back cleanly to raw_text (never internal_error)
            class _SurrogateOutputRefiner(BaseRefiner):
                provider_name = "mock"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    return RefinerResult("corrupted \ud800 output", "mock", "m-surr", 5)

            with mock.patch.object(transcribe, "create_refiner", return_value=_SurrogateOutputRefiner()):
                r_surr_ref = transcribe.transcribe_audio(
                    wav, "wav", refine=True, env=env,
                    transport=_make_dashscope_transport("preserved raw draft"),
                )
            self.assertTrue(r_surr_ref["ok"])
            self.assertFalse(r_surr_ref["refined"])
            self.assertTrue(r_surr_ref["refine_fallback"])
            self.assertEqual(r_surr_ref["refine_error"], "refiner_failed")
            self.assertEqual(r_surr_ref["text"], "preserved raw draft")
            self.assertEqual(r_surr_ref["raw_text"], "preserved raw draft")
            self.assertEqual(r_surr_ref["refiner_provider"], "mock")
            self.assertEqual(r_surr_ref["refiner_model"], "m-surr")

            out_surr_cli = io.BytesIO()
            err_surr_cli = io.StringIO()
            with mock.patch.object(transcribe, "create_refiner", return_value=_SurrogateOutputRefiner()):
                rc_surr_cli = transcribe.cmd_transcribe(
                    as_json=True,
                    stdin_stream=io.BytesIO(json.dumps({
                        "schema_version": 1,
                        "request_id": "d04-surr",
                        "audio_format": "wav",
                        "audio_base64": _b64(wav),
                        "refine": True,
                    }).encode("utf-8")),
                    stdout_stream=out_surr_cli,
                    stderr_stream=err_surr_cli,
                    env=env,
                    transport=_make_dashscope_transport("preserved raw draft"),
                )
            self.assertEqual(rc_surr_cli, transcribe.EXIT_OK)
            self.assertEqual(err_surr_cli.getvalue(), "")
            resp_surr_cli = json.loads(out_surr_cli.getvalue().decode("utf-8"))
            self.assertTrue(resp_surr_cli["ok"])
            self.assertTrue(resp_surr_cli["refine_fallback"])
            self.assertEqual(resp_surr_cli["refine_error"], "refiner_failed")
            self.assertEqual(resp_surr_cli["text"], "preserved raw draft")
            self.assertEqual(resp_surr_cli["raw_text"], "preserved raw draft")

            # Secret inside model / refiner_model metadata is redacted via redact_secrets (M10)
            class _LeakyModelRefiner(BaseRefiner):
                provider_name = "mock"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    return RefinerResult(
                        "ok", "mock", "model-sk-test-dashscope-secret-99999", 5,
                        used_fallback="asr_draft", warning="err",
                    )

            with mock.patch.object(transcribe, "create_refiner", return_value=_LeakyModelRefiner()):
                r_red = transcribe.transcribe_audio(
                    wav, "wav", refine=True, env=env,
                    transport=_make_dashscope_transport("draft"),
                )
            self.assertNotIn("sk-test-dashscope-secret-99999", r_red["refiner_model"])
            self.assertIn("[REDACTED]", r_red["refiner_model"])

            # cmd_transcribe handles KeyboardInterrupt and unexpected Exception safely without leaking stderr
            class _BoomStream:
                def __init__(self, exc: BaseException) -> None:
                    self._exc = exc
                def read(self, _n: int = -1) -> bytes:
                    raise self._exc

            for exc, expected_code in ((KeyboardInterrupt(), "cancelled"), (RuntimeError("secret leak"), "internal_error")):
                out_b = io.BytesIO()
                err_s = io.StringIO()
                rc = transcribe.cmd_transcribe(
                    as_json=True, stdin_stream=_BoomStream(exc),  # type: ignore[arg-type]
                    stdout_stream=out_b, stderr_stream=err_s,
                )
                self.assertEqual(rc, transcribe.EXIT_ERROR)
                self.assertEqual(err_s.getvalue(), "")
                payload = json.loads(out_b.getvalue().decode("utf-8"))
                self.assertEqual(payload["error_code"], expected_code)
                self.assertNotIn("secret leak", payload["error_message"])

    def test_r1_2_total_deadline_across_all_two_stage_asr_providers_and_oauth_probe(self) -> None:
        """R1-2: All two-stage ASR providers and post-OAuth codex probe honor single absolute deadline."""
        wav = _make_speech_wav(0.6)
        with tempfile.TemporaryDirectory(prefix="avi-tr-r12-") as td:
            home = Path(td)
            # 1. DashScope: preparation burns >1000ms -> HTTP never called, returns timeout
            ds_clock = [100.0]
            ds_http_calls: list[str] = []

            def _ds_prep_slow(*a: Any, **kw: Any) -> tuple[str, tuple[str, ...]]:
                _ = (a, kw)
                ds_clock[0] += 1.05
                return "", ()

            def _ds_record_http(req: HttpRequest) -> HttpResponse:
                ds_http_calls.append(req.url)
                return HttpResponse(status=200, headers={}, body=b"{}")

            env_ds = _make_isolated_env(home)
            with mock.patch("agent_voice_input.asr_providers._compose_context_text_with_kept", side_effect=_ds_prep_slow):
                r_ds = transcribe.transcribe_audio(
                    wav, "wav", refine=False, timeout_ms=1000, env=env_ds,
                    transport=_ds_record_http, clock_fn=lambda: ds_clock[0],
                )
            self.assertFalse(r_ds["ok"])
            self.assertEqual(r_ds["error_code"], "timeout")
            self.assertEqual(ds_http_calls, [])

            # 2. Doubao: preparation burns >1000ms -> HTTP never called, returns timeout
            db_clock = [200.0]
            db_http_calls: list[str] = []

            def _db_prep_slow(*a: Any, **kw: Any) -> str | None:
                _ = (a, kw)
                db_clock[0] += 1.05
                return None

            def _db_record_http(req: HttpRequest) -> HttpResponse:
                db_http_calls.append(req.url)
                return HttpResponse(status=200, headers={}, body=b"{}")

            env_db = _make_isolated_env(home, DOUBAO_SPEECH_API_KEY="db-secret-test-key")
            with mock.patch("agent_voice_input.asr_doubao._build_doubao_corpus_context", side_effect=_db_prep_slow):
                r_db = transcribe.transcribe_audio(
                    wav, "wav", refine=False, asr={"provider": "doubao", "model": "bigmodel"},
                    timeout_ms=1000, env=env_db, transport=_db_record_http, clock_fn=lambda: db_clock[0],
                )
            self.assertFalse(r_db["ok"])
            self.assertEqual(r_db["error_code"], "timeout")
            self.assertEqual(db_http_calls, [])

            # Doubao partial prep burn (850ms of 1000ms) -> HTTP receives <= 150ms remaining timeout
            db_clock[0] = 250.0
            db_seen_timeouts: list[float] = []

            def _db_prep_850(*a: Any, **kw: Any) -> str | None:
                _ = (a, kw)
                db_clock[0] += 0.85
                return None

            def _db_ok_http(req: HttpRequest) -> HttpResponse:
                db_seen_timeouts.append(req.timeout_sec)
                db_clock[0] += 0.05
                return HttpResponse(
                    status=200,
                    headers={"x-api-status-code": "20000000"},
                    body=b'{"result":{"text":"doubao ok"}}',
                )

            with mock.patch("agent_voice_input.asr_doubao._build_doubao_corpus_context", side_effect=_db_prep_850):
                r_db_ok = transcribe.transcribe_audio(
                    wav, "wav", refine=False, asr={"provider": "doubao", "model": "bigmodel"},
                    timeout_ms=1000, env=env_db, transport=_db_ok_http, clock_fn=lambda: db_clock[0],
                )
            self.assertTrue(r_db_ok["ok"])
            self.assertEqual(len(db_seen_timeouts), 1)
            self.assertLessEqual(db_seen_timeouts[0], 0.16)

            # 3. DeepSeek & OpenAI (AudioTranscriptionsAsrProvider): prep burns >1000ms -> 0 HTTP calls
            for prov_name, prov_model, extra_env in (
                ("deepseek", "deepseek-asr", {"DEEPSEEK_API_KEY": "sk-deepseek-test-key"}),
                ("openai", "whisper-1", {"OPENAI_API_KEY": "sk-openai-test-key"}),
            ):
                with self.subTest(asr_provider=prov_name):
                    p_clock = [300.0]
                    p_http_calls: list[str] = []

                    def _slow_multipart(*a: Any, **kw: Any) -> tuple[str, bytes]:
                        _ = (a, kw)
                        p_clock[0] += 1.05
                        return "multipart/form-data; boundary=x", b""

                    def _record_p_http(req: HttpRequest) -> HttpResponse:
                        p_http_calls.append(req.url)
                        return HttpResponse(status=200, headers={}, body=b'{"text":"unexpected"}')

                    env_p = _make_isolated_env(home, **extra_env)
                    with mock.patch("agent_voice_input.asr_providers._encode_multipart_formdata", side_effect=_slow_multipart):
                        r_p = transcribe.transcribe_audio(
                            wav, "wav", refine=False, asr={"provider": prov_name, "model": prov_model},
                            timeout_ms=1000, env=env_p,
                            transport=_record_p_http,
                            clock_fn=lambda: p_clock[0],
                        )
                    self.assertFalse(r_p["ok"])
                    self.assertEqual(r_p["error_code"], "timeout")
                    self.assertEqual(p_http_calls, [])

            # 4. Refiner subscription probe after OAuth status check:
            #    (a) OAuth consumes 850ms of 1000ms -> codex probe receives remaining ~150ms (NOT 1000ms!)
            (home / "config.toml").write_text(
                '[asr]\nprovider = "dashscope"\nmodel = "qwen3-asr-flash"\n[refiner]\nprovider = "auto"\n',
                encoding="utf-8",
            )
            oauth_logged_out = {"exists": False, "status": "logged_out", "has_required_scope": False, "corrupted": False}
            probe_clock = [400.0]
            probe_timeouts: list[float] = []

            def _slow_oauth_850(**_kw: Any) -> dict[str, Any]:
                probe_clock[0] += 0.85
                return oauth_logged_out

            def _capture_codex_probe(*_a: Any, **kw: Any) -> dict[str, Any]:
                probe_timeouts.append(float(kw["timeout_sec"]))
                return {"state": "not_logged_in", "bin": "/usr/local/bin/codex", "reason": "Not logged in"}

            with (
                mock.patch("agent_voice_input.config.inspect_chatgpt_oauth_status", side_effect=_slow_oauth_850),
                mock.patch("agent_voice_input.refiner_codex_cli.resolve_codex_cli_status", side_effect=_capture_codex_probe),
            ):
                r_probe_rem = transcribe.transcribe_audio(
                    wav, "wav", refine=True, timeout_ms=1000, env=env_ds,
                    transport=_make_dashscope_transport("raw probe", "Refined probe."),
                    clock_fn=lambda: probe_clock[0],
                )
            self.assertTrue(r_probe_rem["ok"])
            self.assertEqual(len(probe_timeouts), 1)
            self.assertGreater(probe_timeouts[0], 0.0)
            self.assertLessEqual(probe_timeouts[0], 0.16)

            #    (b) OAuth consumes 1050ms of 1000ms -> codex probe MUST NOT start at all; fail-closed refiner_timeout!
            probe_clock[0] = 500.0

            def _slow_oauth_1050(**_kw: Any) -> dict[str, Any]:
                probe_clock[0] += 1.05
                return oauth_logged_out

            with (
                mock.patch("agent_voice_input.config.inspect_chatgpt_oauth_status", side_effect=_slow_oauth_1050),
                mock.patch("agent_voice_input.refiner_codex_cli.resolve_codex_cli_status") as mock_probe_exp,
            ):
                r_probe_exp = transcribe.transcribe_audio(
                    wav, "wav", refine=True, timeout_ms=1000, env=env_ds,
                    transport=_make_dashscope_transport("raw expired"),
                    clock_fn=lambda: probe_clock[0],
                )
            mock_probe_exp.assert_not_called()
            self.assertTrue(r_probe_exp["ok"])
            self.assertFalse(r_probe_exp["refined"])
            self.assertTrue(r_probe_exp["refine_fallback"])
            self.assertEqual(r_probe_exp["refine_error"], "refiner_timeout")
            self.assertEqual(r_probe_exp["refiner_provider"], "codex-cli")

            #    (c) R2-2: OAuth leaves only 10ms (< 50ms probe floor) -> zero probe start, fail-closed refiner_timeout!
            probe_clock[0] = 600.0

            def _slow_oauth_990(**_kw: Any) -> dict[str, Any]:
                probe_clock[0] += 0.99
                return oauth_logged_out

            with (
                mock.patch("agent_voice_input.config.inspect_chatgpt_oauth_status", side_effect=_slow_oauth_990),
                mock.patch("agent_voice_input.refiner_codex_cli.resolve_codex_cli_status") as mock_probe_10ms,
            ):
                r_probe_10ms = transcribe.transcribe_audio(
                    wav, "wav", refine=True, timeout_ms=1000, env=env_ds,
                    transport=_make_dashscope_transport("raw 10ms"),
                    clock_fn=lambda: probe_clock[0],
                )
            mock_probe_10ms.assert_not_called()
            self.assertTrue(r_probe_10ms["ok"])
            self.assertFalse(r_probe_10ms["refined"])
            self.assertTrue(r_probe_10ms["refine_fallback"])
            self.assertEqual(r_probe_10ms["refine_error"], "refiner_timeout")
            self.assertEqual(r_probe_10ms["refiner_provider"], "codex-cli")

    def test_r1_3_cancel_during_refiner_close_and_o3_temp_dir_cleanup_retry(self) -> None:
        """R1-3 + O3: Cancel during refiner.close() beats both success & exception fallback; temp dir retries PermissionError."""
        wav = _make_speech_wav(0.6)
        with tempfile.TemporaryDirectory(prefix="avi-tr-r13-") as td:
            env = _make_isolated_env(Path(td))
            tr = _make_dashscope_transport("sensitive raw transcript")

            # 1. Cancel triggered inside refiner.close() on SUCCESS path
            tok_ok = CancelToken()

            class _CancelOnCloseSuccess(BaseRefiner):
                provider_name = "mock"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    return RefinerResult("Sensitive refined output", "mock", "m1", 5)
                def close(self) -> None:
                    tok_ok.cancel("cancelled")

            with mock.patch.object(transcribe, "create_refiner", return_value=_CancelOnCloseSuccess()):
                r_ok = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr, cancel_token=tok_ok)
            self.assertFalse(r_ok["ok"])
            self.assertEqual(r_ok["error_code"], "cancelled")
            self.assertEqual(r_ok["text"], "")
            self.assertEqual(r_ok["raw_text"], "")

            # 2. Cancel triggered inside refiner.close() on EXCEPTION FALLBACK path
            tok_exc = CancelToken()

            class _CancelOnCloseError(BaseRefiner):
                provider_name = "mock"
                def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                    raise RuntimeError("upstream refiner boom")
                def close(self) -> None:
                    tok_exc.cancel("cancelled")

            with mock.patch.object(transcribe, "create_refiner", return_value=_CancelOnCloseError()):
                r_err = transcribe.transcribe_audio(wav, "wav", refine=True, env=env, transport=tr, cancel_token=tok_exc)
            self.assertFalse(r_err["ok"])
            self.assertEqual(r_err["error_code"], "cancelled")
            self.assertEqual(r_err["text"], "")
            self.assertEqual(r_err["raw_text"], "")

            # 3. O3: _cleanup_isolated_refiner_runtime_dir retries transient PermissionError up to 3 times
            rt_dir = Path(td) / "rt-retry"
            rt_dir.mkdir()
            orig_rmtree = shutil.rmtree
            attempts = [0]

            def _flaky_rmtree(path: Any, *a: Any, **kw: Any) -> None:
                attempts[0] += 1
                if attempts[0] < 3 and not kw.get("ignore_errors"):
                    raise PermissionError("busy handle")
                orig_rmtree(path, *a, **kw)

            with mock.patch.object(transcribe.shutil, "rmtree", side_effect=_flaky_rmtree):
                transcribe._cleanup_isolated_refiner_runtime_dir(rt_dir, sleep_fn=lambda _s: None)
            self.assertEqual(attempts[0], 3)
            self.assertFalse(rt_dir.exists())

    def test_r1_7_request_id_secret_redaction_in_success_and_early_error(self) -> None:
        """R1-7: Sensitive request_id (built-in secret pattern or caller env value) is nulled in responses."""
        wav = _make_speech_wav(0.6)
        wav_b64 = _b64(wav)
        with tempfile.TemporaryDirectory(prefix="avi-tr-r17-") as td:
            caller_secret = "tok-caller-env-secret-98765"
            pattern_secret = "sk-" + "proj-" + "synthetic-secret-" + "1234567890abcdef"
            env = _make_isolated_env(Path(td), CUSTOM_API_TOKEN=caller_secret)

            for secret_rid in (pattern_secret, f"req-{caller_secret}"):
                with self.subTest(secret_rid=secret_rid):
                    # 1. Success response via Python API
                    r_ok = transcribe.transcribe_audio(
                        wav, "wav", refine=False, request_id=secret_rid, env=env,
                        transport=_make_dashscope_transport("hello"),
                    )
                    self.assertTrue(r_ok["ok"])
                    self.assertIsNone(r_ok["request_id"])
                    self.assertNotIn(caller_secret, json.dumps(r_ok))
                    self.assertNotIn(pattern_secret, json.dumps(r_ok))

                    # 2. Pre-config unsupported_version error via CLI (with caller env passed)
                    out_b = io.BytesIO()
                    err_s = io.StringIO()
                    rc = transcribe.cmd_transcribe(
                        as_json=True,
                        stdin_stream=io.BytesIO(json.dumps({
                            "schema_version": 2,
                            "request_id": secret_rid,
                            "audio_format": "wav",
                            "audio_base64": wav_b64,
                            "refine": False,
                        }).encode("utf-8")),
                        stdout_stream=out_b,
                        stderr_stream=err_s,
                        env=env,
                    )
                    self.assertEqual(rc, transcribe.EXIT_INVALID)
                    raw_out = out_b.getvalue().decode("utf-8")
                    resp_err = json.loads(raw_out)
                    self.assertEqual(resp_err["error_code"], "unsupported_version")
                    self.assertIsNone(resp_err["request_id"])
                    self.assertNotIn(caller_secret, raw_out)
                    self.assertNotIn(pattern_secret, raw_out)

            # Normal non-sensitive request_id echoes unchanged
            r_norm = transcribe.transcribe_audio(
                wav, "wav", refine=False, request_id="req-normal-42", env=env,
                transport=_make_dashscope_transport("hello"),
            )
            self.assertTrue(r_norm["ok"])
            self.assertEqual(r_norm["request_id"], "req-normal-42")


class TestConcurrencyCliAndSignals(unittest.TestCase):
    def test_concurrent_requests_are_isolated(self) -> None:
        wav = _make_speech_wav(0.5)
        with tempfile.TemporaryDirectory(prefix="avi-tr-conc-") as td:
            env = _make_isolated_env(Path(td))

            def _worker(i: int) -> dict[str, Any]:
                tag = f"REQ_{i}"
                hw = [f"UniqueTerm{i}"]
                tr = _make_dashscope_transport(f"raw {tag}", f"refined {tag}")
                return transcribe.transcribe_audio(
                    wav, "wav", refine=True, hotwords=hw, context=f"ctx {tag}",
                    request_id=tag, env=env, transport=tr,
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_worker, range(8)))
            for i, resp in enumerate(results):
                self.assertTrue(resp["ok"])
                self.assertEqual(resp["request_id"], f"REQ_{i}")
                self.assertEqual(resp["raw_text"], f"raw REQ_{i}")
                self.assertEqual(resp["text"], f"refined REQ_{i}")

    def test_cli_early_lazy_dispatch_and_global_config_passthrough(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-tr-cli-") as td:
            cfg_path = Path(td) / "custom.toml"
            cfg_path.write_text('[asr]\nprovider = "dashscope"\n', encoding="utf-8")
            seen: dict[str, Any] = {}

            def _fake_cmd(**kw: Any) -> int:
                seen.update(kw)
                return 0

            with mock.patch("agent_voice_input.transcribe.cmd_transcribe", side_effect=_fake_cmd):
                rc = cli.main(["--config", str(cfg_path), "transcribe", "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(seen["as_json"])
            self.assertEqual(seen["config_path"], str(cfg_path))
            self.assertEqual(seen["unsupported_flags"], ())

            seen.clear()
            with mock.patch("agent_voice_input.transcribe.cmd_transcribe", side_effect=_fake_cmd):
                rc = cli.main(["transcribe", "--config", str(cfg_path), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(seen["config_path"], str(cfg_path))
            self.assertEqual(seen["unsupported_flags"], ())

    def test_b01_cli_transcribe_rejects_global_override_flags_and_allows_config(self) -> None:
        """B-01: Top-level override flags are rejected before stdin/decode/probe/network; --config still works."""
        wav = _make_speech_wav(0.6)
        req_payload = json.dumps({
            "schema_version": 1,
            "request_id": "b01-1",
            "audio_format": "wav",
            "audio_base64": _b64(wav),
            "refine": False,
        }).encode("utf-8")

        # Ensure every non-config global optional flag on cli._build_parser() is covered by _COMMON_OVERRIDE_SPECS.
        parser = cli._build_parser()
        covered_dests = {attr for attr, _cfg_key, _flag in cli._COMMON_OVERRIDE_SPECS}
        top_dests = {
            act.dest
            for act in parser._actions
            if act.option_strings and act.dest not in ("help", "version", "config")
        }
        self.assertEqual(top_dests, covered_dests)

        flag_cases: list[tuple[list[str], list[str]]] = [
            (["--asr", "openai", "transcribe", "--json"], ["--asr"]),
            (["--asr-provider", "openai", "transcribe", "--json"], ["--asr"]),
            (["--refiner", "off", "transcribe", "--json"], ["--refiner"]),
            (["--refiner-provider", "off", "transcribe", "--json"], ["--refiner"]),
            (["--asr-model", "whisper-1", "transcribe", "--json"], ["--asr-model"]),
            (["--refiner-model", "gpt-5", "transcribe", "--json"], ["--refiner-model"]),
            (["--asr-api", "chat-completions", "transcribe", "--json"], ["--asr-api"]),
            (["--refiner-api", "responses", "transcribe", "--json"], ["--refiner-api"]),
            (["--asr-effort", "", "transcribe", "--json"], ["--asr-effort"]),
            (["--refiner-effort", "high", "transcribe", "--json"], ["--refiner-effort"]),
            (["--effort", "low", "transcribe", "--json"], ["--refiner-effort"]),
            (["--hotkey", "F18", "transcribe", "--json"], ["--hotkey"]),
            (
                ["--config", "/tmp/c.toml", "--asr", "openai", "--refiner", "off", "--asr-model", "whisper-1", "transcribe", "--json"],
                ["--asr", "--asr-model", "--refiner"],
            ),
        ]

        for argv, expected_flags in flag_cases:
            with self.subTest(argv=argv):
                out_raw = io.BytesIO()
                out_wrap = io.TextIOWrapper(out_raw, encoding="utf-8")
                err_wrap = io.StringIO()
                with (
                    mock.patch.object(sys, "stdout", out_wrap),
                    mock.patch.object(sys, "stderr", err_wrap),
                    mock.patch.object(transcribe, "_read_stdin_interruptible", side_effect=AssertionError("must not read stdin")),
                    mock.patch.object(transcribe, "load_config", side_effect=AssertionError("must not load config")),
                    mock.patch.object(transcribe, "decode_audio_bytes_to_wav", side_effect=AssertionError("must not decode")),
                    mock.patch.object(transcribe, "create_asr_provider", side_effect=AssertionError("must not create asr")),
                    mock.patch.object(transcribe, "resolve_pipeline_snapshot", side_effect=AssertionError("must not probe")),
                ):
                    rc = cli.main(argv)
                out_wrap.flush()
                self.assertEqual(rc, transcribe.EXIT_INVALID)
                self.assertEqual(err_wrap.getvalue(), "")
                lines = out_raw.getvalue().decode("utf-8").splitlines()
                self.assertEqual(len(lines), 1)
                resp = json.loads(lines[0])
                self.assertEqual(set(resp.keys()), _EXPECTED_RESPONSE_KEYS)
                self.assertEqual(resp["schema_version"], transcribe.SCHEMA_VERSION)
                self.assertFalse(resp["ok"])
                self.assertEqual(resp["error_code"], "invalid_request")
                self.assertIn("--config", resp["error_message"])
                for flg in expected_flags:
                    self.assertIn(flg, resp["error_message"])

        # Without --json: stderr reports --json, --config, and conflicting flag, stdout empty, exit code 2
        out_nojson = io.BytesIO()
        out_nojson_wrap = io.TextIOWrapper(out_nojson, encoding="utf-8")
        err_nojson = io.StringIO()
        with (
            mock.patch.object(sys, "stdout", out_nojson_wrap),
            mock.patch.object(sys, "stderr", err_nojson),
            mock.patch.object(transcribe, "_read_stdin_interruptible", side_effect=AssertionError("must not read stdin")),
        ):
            rc_nojson = cli.main(["--asr", "openai", "transcribe"])
        out_nojson_wrap.flush()
        self.assertEqual(rc_nojson, transcribe.EXIT_INVALID)
        self.assertEqual(out_nojson.getvalue(), b"")
        self.assertIn("--json", err_nojson.getvalue())
        self.assertIn("--config", err_nojson.getvalue())
        self.assertIn("--asr", err_nojson.getvalue())

        # Direct cmd_transcribe redacts sensitive text and skips blank entries in unsupported_flags
        out_red = io.BytesIO()
        err_red = io.StringIO()
        red_env = {"OPENAI_API_KEY": "sk-top-secret-flag-99999"}
        rc_red = transcribe.cmd_transcribe(
            as_json=True,
            unsupported_flags=("", "--asr", "sk-top-secret-flag-99999"),
            stdout_stream=out_red,
            stderr_stream=err_red,
            env=red_env,
        )
        self.assertEqual(rc_red, transcribe.EXIT_INVALID)
        self.assertEqual(err_red.getvalue(), "")
        resp_red = json.loads(out_red.getvalue().decode("utf-8"))
        self.assertEqual(resp_red["error_code"], "invalid_request")
        self.assertIn("--asr", resp_red["error_message"])
        self.assertNotIn("sk-top-secret-flag-99999", resp_red["error_message"])
        self.assertIn("[REDACTED]", resp_red["error_message"])

        # End-to-end: --config <path> transcribe --json (and transcribe --config <path> --json) still succeed!
        with tempfile.TemporaryDirectory(prefix="avi-tr-b01-cfg-") as td:
            home = Path(td)
            cfg_path = home / "custom.toml"
            cfg_path.write_text(
                '[asr]\nprovider = "dashscope"\nmodel = "qwen3-asr-flash"\n[refiner]\nprovider = "off"\n',
                encoding="utf-8",
            )
            iso_env = _make_isolated_env(home)
            captured: list[dict[str, Any]] = []
            for argv in (
                ["--config", str(cfg_path), "transcribe", "--json"],
                ["transcribe", "--config", str(cfg_path), "--json"],
            ):
                with self.subTest(ok_argv=argv):
                    in_wrap = io.TextIOWrapper(io.BytesIO(req_payload), encoding="utf-8")
                    out_ok = io.BytesIO()
                    out_ok_wrap = io.TextIOWrapper(out_ok, encoding="utf-8")
                    err_ok = io.StringIO()
                    orig_cmd = transcribe.cmd_transcribe

                    def _bind_transport(**kw: Any) -> int:
                        kw["env"] = iso_env
                        kw["transport"] = _make_dashscope_transport("config ok", captured=captured)
                        return orig_cmd(**kw)

                    with (
                        mock.patch.object(sys, "stdin", in_wrap),
                        mock.patch.object(sys, "stdout", out_ok_wrap),
                        mock.patch.object(sys, "stderr", err_ok),
                        mock.patch.object(transcribe, "cmd_transcribe", side_effect=_bind_transport),
                    ):
                        rc_ok = cli.main(argv)
                    out_ok_wrap.flush()
                    self.assertEqual(rc_ok, transcribe.EXIT_OK)
                    self.assertEqual(err_ok.getvalue(), "")
                    resp_ok = json.loads(out_ok.getvalue().decode("utf-8"))
                    self.assertTrue(resp_ok["ok"])
                    self.assertEqual(resp_ok["text"], "config ok")
                    self.assertEqual(resp_ok["provider"], "dashscope")
                    self.assertEqual(resp_ok["model"], "qwen3-asr-flash")
            self.assertEqual(len(captured), 2)

        # Subprocess verification: cli transcribe --json does not import daemon/control_ipc or create daemon.log
        with tempfile.TemporaryDirectory(prefix="avi-tr-sub-") as td:
            env = {
                "PYTHONPATH": str(SRC_DIR),
                "AGENT_VOICE_INPUT_HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(Path(td) / "rt"),
            }
            if os.name == "nt":
                for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"):
                    if k in os.environ:
                        env[k] = os.environ[k]
            script = (
                "import io, sys; "
                "sys.stdin = io.TextIOWrapper(io.BytesIO(b'{}')); "
                "from agent_voice_input.cli import main; "
                "rc = main(['transcribe', '--json']); "
                "heavy = [m for m in ('agent_voice_input.daemon', 'agent_voice_input.control_ipc', 'agent_voice_input.general_history_store') if m in sys.modules]; "
                "assert not heavy, f'loaded desktop modules: {heavy}'; "
                "sys.exit(rc)"
            )
            p = subprocess.run(
                [sys.executable, "-c", script],
                env=env, capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(p.returncode, transcribe.EXIT_INVALID, p.stderr)
            self.assertEqual(p.stderr, "")
            self.assertFalse((Path(td) / "rt").exists())

    @unittest.skipIf(os.name == "nt", "POSIX SIGTERM subprocess cancellation test")
    def test_sigterm_cancels_cleanly_without_orphans(self) -> None:
        """M5 + M11: SIGTERM cancels real managed child process (no orphan), interrupts blocking stdin, and overrides late exit."""
        wav_b64 = _b64(_make_speech_wav(0.6))
        req_json = json.dumps({
            "schema_version": 1, "request_id": "sig-1",
            "audio_format": "wav", "audio_base64": wav_b64, "refine": False,
        })
        # 1. Active real child subprocess managed via spawn_process_tree -> SIGTERM terminates & reaps child (no orphan!)
        script_child = "\n".join([
            "import subprocess, sys, time",
            "from unittest import mock",
            "from agent_voice_input import _os_compat, cli, transcribe",
            "from agent_voice_input.llm_common import AsrResult",
            "class _SlowWithChild:",
            "    provider_name = 'slow'",
            "    single_hop = False",
            "    def transcribe(self, wav, context=None, cancel_token=None):",
            "        tree = _os_compat.spawn_process_tree(",
            "            [sys.executable, '-c', 'import time; time.sleep(30)'],",
            "            popen_fn=subprocess.Popen, stdin=subprocess.DEVNULL,",
            "            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,",
            "        )",
            "        try:",
            "            with cancel_token.on_cancel(lambda: tree.terminate(hard=True)):",
            "                sys.stderr.write(f'READY {tree.proc.pid}\\n'); sys.stderr.flush()",
            "                dl = time.monotonic() + 10.0",
            "                while time.monotonic() < dl:",
            "                    if cancel_token.is_cancelled():",
            "                        return AsrResult('', 'slow', 'm', 1)",
            "                    time.sleep(0.01)",
            "            return AsrResult('late', 'slow', 'm', 1)",
            "        finally:",
            "            tree.terminate(hard=True)",
            "            tree.proc.wait(timeout=2.0)",
            "            tree.close()",
            "with mock.patch.object(transcribe, 'create_asr_provider', return_value=_SlowWithChild()):",
            "    sys.exit(cli.main(['transcribe', '--json']))",
        ])
        with tempfile.TemporaryDirectory(prefix="avi-tr-sig-") as td:
            env = {
                "PYTHONPATH": str(SRC_DIR),
                "AGENT_VOICE_INPUT_HOME": td,
                "DASHSCOPE_API_KEY": "sk-test-sig-secret",
            }
            proc = subprocess.Popen(
                [sys.executable, "-c", script_child],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env,
            )
            child_pid = -1
            try:
                assert proc.stdin is not None and proc.stderr is not None and proc.stdout is not None
                proc.stdin.write(req_json.encode("utf-8"))
                proc.stdin.close()
                ready_line = _readline_with_timeout(proc.stderr, timeout_sec=5.0).decode("utf-8").strip()
                self.assertTrue(ready_line.startswith("READY "), f"unexpected ready line: {ready_line!r}")
                child_pid = int(ready_line.split()[1])
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=5.0)
                out_bytes = proc.stdout.read()
                err_bytes = proc.stderr.read()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
            self.assertEqual(proc.returncode, transcribe.EXIT_ERROR)
            self.assertEqual(err_bytes, b"")
            resp = json.loads(out_bytes.decode("utf-8").strip())
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error_code"], "cancelled")
            self.assertEqual(resp["request_id"], "sig-1")
            # Confirm real child subprocess is dead (no orphan process!)
            self.assertGreater(child_pid, 0)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

            # 2. Blocking stdin (open pipe without EOF) receives SIGTERM -> exits promptly as cancelled (M5)
            script_stdin = "\n".join([
                "import sys",
                "from agent_voice_input import cli, transcribe",
                "orig_read = transcribe._read_stdin_interruptible",
                "def _wrapped(*a, **kw):",
                "    sys.stderr.write('STDIN_READY\\n'); sys.stderr.flush()",
                "    return orig_read(*a, **kw)",
                "transcribe._read_stdin_interruptible = _wrapped",
                "sys.exit(cli.main(['transcribe', '--json']))",
            ])
            proc2 = subprocess.Popen(
                [sys.executable, "-c", script_stdin],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env,
            )
            try:
                assert proc2.stdin is not None and proc2.stderr is not None and proc2.stdout is not None
                ready2 = _readline_with_timeout(proc2.stderr, timeout_sec=5.0).decode("utf-8").strip()
                self.assertEqual(ready2, "STDIN_READY")
                # Write partial JSON and deliberately keep stdin OPEN!
                proc2.stdin.write(b'{"schema_version":1')
                proc2.stdin.flush()
                proc2.send_signal(signal.SIGTERM)
                proc2.wait(timeout=5.0)
                out2 = proc2.stdout.read()
                err2 = proc2.stderr.read()
            finally:
                if proc2.poll() is None:
                    proc2.kill()
                    proc2.wait(timeout=2.0)
                for pipe in (proc2.stdin, proc2.stdout, proc2.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
            self.assertEqual(proc2.returncode, transcribe.EXIT_ERROR)
            self.assertEqual(err2, b"")
            resp2 = json.loads(out2.decode("utf-8").strip())
            self.assertFalse(resp2["ok"])
            self.assertEqual(resp2["error_code"], "cancelled")

            # 3. Late SIGTERM arriving just as _handle_request_payload returns ok=True -> unified exit returns cancelled (M5)
            script_late = "\n".join([
                "import os, signal, sys",
                "from unittest import mock",
                "from agent_voice_input import cli, transcribe",
                "def _late_ok(*a, **kw):",
                "    os.kill(os.getpid(), signal.SIGTERM)",
                "    return transcribe._build_response(request_id='late-1', ok=True, text='must not leak', raw_text='must not leak')",
                "with mock.patch.object(transcribe, '_handle_request_payload', side_effect=_late_ok):",
                "    sys.exit(cli.main(['transcribe', '--json']))",
            ])
            proc3 = subprocess.run(
                [sys.executable, "-c", script_late],
                input=b"{}", capture_output=True, timeout=10, env=env, check=False,
            )
            self.assertEqual(proc3.returncode, transcribe.EXIT_ERROR)
            self.assertEqual(proc3.stderr, b"")
            resp3 = json.loads(proc3.stdout.decode("utf-8").strip())
            self.assertFalse(resp3["ok"])
            self.assertEqual(resp3["error_code"], "cancelled")
            self.assertEqual(resp3["text"], "")
            self.assertEqual(resp3["request_id"], "late-1")


class TestTranscribeLifecycleAndPipeCancel(unittest.TestCase):
    """Verify ASR provider close() cleanup on all exits and in-process POSIX pipe cancellation."""

    def test_transcribe_audio_closes_asr_provider_on_single_hop_success_and_exception(self) -> None:
        wav = _make_speech_wav()
        env = {"HOME": "/nonexistent-test-home", "OPENAI_API_KEY": "sk-openai-test-key"}

        # 1. single_hop early exit still calls asr_provider.close()
        closed_single = []
        single_prov = mock.Mock(provider_name="codex-cli", single_hop=True)
        single_prov.close.side_effect = lambda: closed_single.append("closed")
        with mock.patch.object(transcribe, "create_asr_provider", return_value=single_prov):
            resp = transcribe.transcribe_audio(wav, "wav", env=env)
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error_code"], "unsupported_asr_mode")
        self.assertEqual(closed_single, ["closed"])

        # 2. normal success return calls asr_provider.close()
        closed_ok = []
        ok_prov = mock.Mock(provider_name="openai", single_hop=False, supports_deadline=False)
        ok_prov.transcribe.return_value = AsrResult(
            text="hello", provider="openai", model="gpt-4o-mini-transcribe", latency_ms=10
        )
        ok_prov.close.side_effect = lambda: closed_ok.append("closed")
        with mock.patch.object(transcribe, "create_asr_provider", return_value=ok_prov):
            resp_ok = transcribe.transcribe_audio(wav, "wav", env=env)
        self.assertTrue(resp_ok["ok"])
        self.assertEqual(resp_ok["text"], "hello")
        self.assertEqual(closed_ok, ["closed"])

        # 3. unexpected exception propagates cleanly while still calling asr_provider.close()
        closed_err = []
        err_prov = mock.Mock(provider_name="openai", single_hop=False, supports_deadline=False)
        err_prov.transcribe.side_effect = RuntimeError("unexpected boom")
        err_prov.close.side_effect = lambda: closed_err.append("closed")
        with mock.patch.object(transcribe, "create_asr_provider", return_value=err_prov):
            with self.assertRaisesRegex(RuntimeError, "unexpected boom"):
                transcribe.transcribe_audio(wav, "wav", env=env)
        self.assertEqual(closed_err, ["closed"])

    @unittest.skipUnless(os.name == "posix", "POSIX os.pipe() selector wakeup")
    def test_read_stdin_interruptible_real_posix_pipe_cancel_eof_and_limit(self) -> None:
        # 1. Pre-cancelled flag raises immediately
        with self.assertRaises(OperationCancelled):
            transcribe._read_stdin_interruptible(io.BytesIO(b"abc"), 64, -1, lambda: True)

        # 2. Blocking real os.pipe() wakes immediately when sig_r_fd becomes readable (bounded worker thread)
        in_r, in_w = os.pipe()
        sig_r, sig_w = os.pipe()
        in_f = os.fdopen(in_r, "rb", buffering=0)
        entered_wait = threading.Event()
        sig_check_calls = 0
        outcome: list[tuple[str, object]] = []

        def _check_sig_and_notify() -> bool:
            nonlocal sig_check_calls
            sig_check_calls += 1
            # Call 1: pre-loop check; Call 2: before first select (reads partial);
            # Call 3+: right before blocking select waiting for more bytes or sig_r_fd.
            if sig_check_calls >= 3:
                entered_wait.set()
            return False

        def _run_cancel_read() -> None:
            try:
                data = transcribe._read_stdin_interruptible(
                    in_f, 1024, sig_r, _check_sig_and_notify
                )
                outcome.append(("data", data))
            except BaseException as exc:
                outcome.append(("exc", exc))

        th: threading.Thread | None = None
        try:
            os.set_blocking(sig_r, False)
            os.write(in_w, b'{"partial":')
            th = threading.Thread(target=_run_cancel_read, daemon=True)
            th.start()
            self.assertTrue(entered_wait.wait(timeout=2.0), "reader never entered blocking wait")
            t0 = time.monotonic()
            os.write(sig_w, b"\x01")
            th.join(timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertFalse(th.is_alive(), "_read_stdin_interruptible hung instead of waking on sig_r_fd")
            self.assertLess(elapsed, 2.0)
            self.assertEqual(len(outcome), 1)
            self.assertEqual(outcome[0][0], "exc")
            self.assertIsInstance(outcome[0][1], OperationCancelled)
        finally:
            if in_w >= 0:
                os.close(in_w)
                in_w = -1
            if th is not None and th.is_alive():
                th.join(timeout=2.0)
            in_f.close()
            for fd in (sig_r, sig_w):
                os.close(fd)

        # 3. Real os.pipe() normal read to EOF returns complete payload
        in_r2, in_w2 = os.pipe()
        sig_r2, sig_w2 = os.pipe()
        in_f2 = os.fdopen(in_r2, "rb", buffering=0)
        try:
            os.write(in_w2, b"hello ")
            os.write(in_w2, b"world")
            os.close(in_w2)
            in_w2 = -1
            got = transcribe._read_stdin_interruptible(in_f2, 1024, sig_r2, lambda: False)
            self.assertEqual(got, b"hello world")
        finally:
            in_f2.close()
            for fd in (in_w2, sig_r2, sig_w2):
                if fd >= 0:
                    os.close(fd)

        # 4. Real os.pipe() stops at max_bytes + 1 without blocking for EOF (bounded worker thread)
        in_r3, in_w3 = os.pipe()
        sig_r3, sig_w3 = os.pipe()
        in_f3 = os.fdopen(in_r3, "rb", buffering=0)
        limit_outcome: list[tuple[str, object]] = []

        def _run_limit_read() -> None:
            try:
                limit_outcome.append(
                    ("data", transcribe._read_stdin_interruptible(in_f3, 4, sig_r3, lambda: False))
                )
            except BaseException as exc:
                limit_outcome.append(("exc", exc))

        th3: threading.Thread | None = None
        try:
            os.write(in_w3, b"0123456789")
            th3 = threading.Thread(target=_run_limit_read, daemon=True)
            th3.start()
            th3.join(timeout=2.0)
            self.assertFalse(th3.is_alive(), "_read_stdin_interruptible hung instead of stopping at max_bytes+1")
            self.assertEqual(limit_outcome, [("data", b"01234")])
        finally:
            if in_w3 >= 0:
                os.close(in_w3)
                in_w3 = -1
            if th3 is not None and th3.is_alive():
                th3.join(timeout=2.0)
            in_f3.close()
            for fd in (sig_r3, sig_w3):
                os.close(fd)

        # 5. Regular file takes direct read fast path
        sig_r4, sig_w4 = os.pipe()
        try:
            with tempfile.TemporaryFile() as tf:
                tf.write(b"regular-file-payload")
                tf.seek(0)
                got4 = transcribe._read_stdin_interruptible(tf, 64, sig_r4, lambda: False)
                self.assertEqual(got4, b"regular-file-payload")
        finally:
            os.close(sig_r4)
            os.close(sig_w4)

        # 6. sig_r_fd < 0 fallback reads directly
        self.assertEqual(
            transcribe._read_stdin_interruptible(io.BytesIO(b"fallback"), 64, -1, lambda: False),
            b"fallback",
        )


if __name__ == "__main__":
    unittest.main()
