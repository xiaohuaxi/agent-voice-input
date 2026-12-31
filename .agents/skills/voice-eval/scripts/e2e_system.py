#!/usr/bin/env python3
"""Zero-disruption end-to-end live system test suite for agent-voice-input.

Exercises the complete real pipeline in strict isolation from the user's desktop,
clipboard, global hotkey, and host daemon:
  Real human-speech WAV (cached system TTS or --wav)
  -> Real Stage 1 ASR provider
  -> Real multi-chunk <session_reference_log> context sync
  -> Real Stage 2 stateless Refiner (prewarm + prefix-cache hit verification)
  -> Real VoiceInputDaemon UNIX socket IPC & back-to-back serial utterance queue
  -> Real isolated `tmux -L avi-e2e-*` pane buffer paste & capture-pane readback
  -> CLI `doctor` & `doctor --ping`, non-Git folder context & shallow files, SSH crosstalk veto, `status --history`, `diag.jsonl` (0600, zero prose), `failed/` staging, and `diagnose_live.py --json`.
"""
from __future__ import annotations

import argparse
import base64
from collections import deque
import contextlib
import dataclasses
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Mapping
import uuid

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from agent_voice_input import __version__  # noqa: E402
from agent_voice_input import (  # noqa: E402
    _tmux,
    platform_macos,
    platform_wsl,
    refiner_core as refiner_core_mod,
)
from agent_voice_input._remote_probe import (  # noqa: E402
    _is_agy_subagent,
    _read_claude_root_meta,
    _read_codex_root_meta,
    discover_cli_prior_sessions_with_status,
    select_cold_start_prior_candidate,
)
from agent_voice_input.asr_base import AsrError, BaseAsrProvider  # noqa: E402
from agent_voice_input.asr_providers import ChatAudioAsrProvider, GeminiAudioProvider, create_asr_provider  # noqa: E402
from agent_voice_input.audio_proc import (  # noqa: E402
    AudioConfig,
    decode_to_16k_mono_pcm,
    ensure_16k_mono_s16_wav,
    list_failed_audios,
    list_saved_recordings,
    pack_pcm16_mono_wav,
    process_wav,
)
from agent_voice_input.cli_ping import DOCTOR_PING_TIMEOUT_SEC  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    Config,
    ensure_secure_dir,
    expand_user_path,
    get_runtime_dir,
    load_config,
    redact_secrets,
    resolve_archive_audio_dir,
)
from agent_voice_input.daemon import (  # noqa: E402
    DIAG_FILENAME,
    VoiceInputDaemon,
    read_diag_history,
    send_control_command,
)
from agent_voice_input.hotwords import resolve_personal_hotwords_path  # noqa: E402
from agent_voice_input.http_retry import detect_policy_block_reason  # noqa: E402
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.platform_wsl import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner import create_refiner, resolve_pipeline_snapshot  # noqa: E402
from agent_voice_input.refiner_core import NoopRefiner, RefinerResult  # noqa: E402
from agent_voice_input.remote_ssh import SSH_DOCTOR_PING_TIMEOUT_SEC  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_registry import write_session_registry_entry  # noqa: E402


def _replace_refiner_cfg(ref_cfg: Any, **changes: Any) -> Any:
    """Clone ``RefinerConfig`` without turning default model/effort into explicit overrides."""
    if "model" not in changes and not getattr(ref_cfg, "_model_explicit", False):
        changes["model"] = ""
    if "effort" not in changes and not getattr(ref_cfg, "_effort_explicit", False):
        changes["effort"] = ""
    cloned = dataclasses.replace(ref_cfg, **changes)
    if "provider" not in changes and getattr(ref_cfg, "_configured_as_codex", False):
        cloned._configured_as_codex = True
    return cloned


@contextlib.contextmanager
def _intercept_c8b_refiner_request_blocks(
    captured: list[tuple[list[str], str]],
    lock: threading.Lock,
) -> Any:
    """Intercept ``refiner_core.build_refiner_request_blocks`` for all Stage 2 refiners and restore on exit."""
    orig_build_ref_blocks = refiner_core_mod.build_refiner_request_blocks

    def _spy_build_ref_blocks(*b_args: Any, **b_kwargs: Any) -> tuple[list[str], str]:
        blks, final_blk = orig_build_ref_blocks(*b_args, **b_kwargs)
        with lock:
            captured.append((list(blks), str(final_blk)))
        return blks, final_blk

    refiner_core_mod.build_refiner_request_blocks = _spy_build_ref_blocks  # type: ignore[assignment]
    try:
        yield
    finally:
        refiner_core_mod.build_refiner_request_blocks = orig_build_ref_blocks  # type: ignore[assignment]


def _prepare_isolated_e2e_refiner_guard(
    *,
    cfg: Config,
    creds: Any,
    host_pipe: Mapping[str, Any],
    e2e_env: Mapping[str, str],
) -> tuple[Config, tuple[str, ...], str | None]:
    """Lock isolated runs to ``chatgpt`` in memory when host selects ChatGPT OAuth.

    Never mutates or rewrites host config files and never copies rotatable OAuth
    ``refresh_token`` files into temporary ``AGENT_VOICE_INPUT_HOME`` (preventing
    concurrent ``refresh_token_reused`` revocation or silent fallback to paid API
    keys). Returns ``(locked_cfg, doctor_extra_args, block_msg)``.
    """
    ref_info = host_pipe.get("refiner") if isinstance(host_pipe.get("refiner"), Mapping) else {}
    host_ref_prov = str(ref_info.get("provider") or "").strip().lower()
    host_ref_bypassed = bool(ref_info.get("bypassed"))
    if host_ref_prov not in ("chatgpt", "codex-cli"):
        return cfg, (), None

    locked_cfg = dataclasses.replace(
        cfg,
        refiner=_replace_refiner_cfg(cfg.refiner, provider=host_ref_prov),
    )
    extra_args: list[str] = ["--refiner", host_ref_prov]
    if host_ref_prov == "codex-cli":
        if cfg.refiner.has_explicit_model(host_ref_prov):
            extra_args.extend(("--refiner-model", cfg.refiner.model.strip()))
        if cfg.refiner.has_explicit_effort(host_ref_prov):
            extra_args.extend(("--refiner-effort", cfg.refiner.effort.strip()))
    doctor_extra_args = tuple(extra_args)
    if host_ref_bypassed:
        return locked_cfg, doctor_extra_args, None
    iso_pipe = resolve_pipeline_snapshot(locked_cfg, creds, e2e_env).explain(
        locked_cfg, e2e_env
    )
    iso_ref_ready = bool((iso_pipe.get("refiner") or {}).get("ready"))
    if iso_ref_ready:
        return locked_cfg, doctor_extra_args, None
    if host_ref_prov == "codex-cli":
        msg = (
            "Isolated e2e_system.py blocked: host refiner resolves to 'codex-cli' (local Codex CLI "
            "ChatGPT subscription), which is not ready in the isolated environment, and isolated runs "
            "refuse silent fallback to paid API keys. "
            "Pass --config pointing to a ready refiner (e.g. refiner.provider = \"off\" or "
            "an explicit API-key provider) for isolated E2E runs."
        )
        return locked_cfg, doctor_extra_args, msg
    msg = (
        "Isolated e2e_system.py blocked: host refiner resolves to 'chatgpt' (ChatGPT OAuth), "
        "and isolated runs deliberately refuse to copy rotatable OAuth refresh_token files into "
        "temporary AGENT_VOICE_INPUT_HOME (to prevent refresh_token_reused revocation) and "
        "refuse silent fallback to paid API keys. "
        "Pass --config pointing to a non-chatgpt refiner (e.g. refiner.provider = \"off\" or "
        "an explicit API-key provider) for isolated E2E runs."
    )
    return locked_cfg, doctor_extra_args, msg


def _compute_c1_doctor_timeouts(cfg: Config) -> tuple[float, float]:
    """Compute outer timeouts for offline ``doctor`` and ``doctor --ping`` from active probes."""
    if sys.platform == "darwin":
        base_offline = max(
            25.0,
            float(platform_macos.MAC_SHIM_COMPILE_TIMEOUT_SEC)
            + float(platform_macos.MAC_SHIM_SELF_CHECK_TIMEOUT_SEC)
            + 15.0,
        )
    elif platform_wsl.is_wsl():
        base_offline = max(25.0, float(platform_wsl.WSL_SHIM_COLD_TIMEOUT_SEC) + 15.0)
    else:
        base_offline = 25.0
    asr_probes = 1
    ref_probes = 1 if (cfg.refiner.provider or "").strip().lower() != "off" else 0
    remote_hosts = len(cfg.remote.hosts)
    ping_timeout = (
        base_offline
        + (asr_probes + ref_probes) * float(DOCTOR_PING_TIMEOUT_SEC)
        + remote_hosts * float(SSH_DOCTOR_PING_TIMEOUT_SEC)
        + 5.0
    )
    return base_offline, ping_timeout


def _coerce_timeout_stream(val: bytes | str | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _check_c8b_refiner_fallback(
    refiner_fallback: str, *, expects_stage2: bool, single_hop: bool
) -> str | None:
    """Validate C8b ``refiner_fallback`` across two-stage, single-hop passthrough, and pure-ASR modes."""
    fb = str(refiner_fallback or "").strip()
    if expects_stage2:
        return f"8b_refiner_fallback({fb!r})" if fb else None
    if single_hop:
        return (
            f"8b_refiner_fallback({fb!r}!='single_hop_passthrough')"
            if fb != "single_hop_passthrough"
            else None
        )
    return f"8b_refiner_fallback({fb!r})" if fb else None


def _run_c1_doctor_cmd(
    argv: list[str], *, env: Mapping[str, str], timeout: float
) -> tuple[int | None, str, str, bool]:
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=dict(env),
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or ""), (proc.stderr or ""), False
    except subprocess.TimeoutExpired as exc:
        return (
            None,
            _coerce_timeout_stream(exc.stdout),
            _coerce_timeout_stream(exc.stderr),
            True,
        )


_C1_FAIL_LINE_RE = re.compile(r"\bFAIL\b")
_C1_FAILURE_MAX_ITEM_CHARS = 160


def _sanitize_c1_diag_line(line: str, max_chars: int = _C1_FAILURE_MAX_ITEM_CHARS) -> str:
    compact = " ".join(str(line or "").split())
    if len(compact) > max_chars:
        compact = compact[:max_chars].rstrip() + "..."
    return compact.replace("|", "\\|")


def _format_c1_failures(
    stdout: str,
    stderr: str,
    *,
    redact_fn: Callable[[str], str],
    limit: int = 3,
) -> str:
    """Redact C1 ``doctor`` output and extract concise single-line failure diagnostics."""
    max_items = max(0, int(limit))
    if max_items == 0:
        return ""
    safe_stdout = str(redact_fn(stdout or ""))
    safe_stderr = str(redact_fn(stderr or ""))
    stdout_lines = [" ".join(ln.split()) for ln in safe_stdout.splitlines() if ln.strip()]
    stderr_lines = [" ".join(ln.split()) for ln in safe_stderr.splitlines() if ln.strip()]

    fail_lines = [
        ln
        for ln in (*stdout_lines, *stderr_lines)
        if not ln.startswith("Next:") and _C1_FAIL_LINE_RE.search(ln)
    ]
    if fail_lines:
        kept = [_sanitize_c1_diag_line(ln) for ln in fail_lines[:max_items]]
        overflow = len(fail_lines) - len(kept)
        joined = "; ".join(kept)
        return f"{joined} (+{overflow} more)" if overflow > 0 else joined

    if stderr_lines:
        summary = (
            stderr_lines[-1]
            if stderr_lines[0].startswith("Traceback (most recent call last):") and len(stderr_lines) > 1
            else stderr_lines[0]
        )
        return _sanitize_c1_diag_line(summary)
    if stdout_lines:
        return _sanitize_c1_diag_line(stdout_lines[0])
    return ""


class _PolicyAbortStop(Exception):
    """Internal control-flow signal to skip remaining live E2E checks after policy circuit breaker trips."""


def _detect_record_policy_block(rec: Mapping[str, Any]) -> str:
    """Detect a policy/safety block or model refusal from a daemon result record."""
    for field in ("refiner_warning", "error"):
        val = str(rec.get(field) or "").strip()
        if val and (reason := detect_policy_block_reason(val)):
            return reason
    return ""


def _detect_c1_ping_policy_block(ping_stdout: str, ping_stderr: str) -> str:
    """Detect a policy/safety block or model refusal in failed ``doctor --ping`` output lines."""
    for raw_line in (ping_stdout or "").splitlines():
        line = raw_line.strip()
        if line and _C1_FAIL_LINE_RE.search(line):
            if reason := detect_policy_block_reason(line):
                return reason
    for raw_line in (ping_stderr or "").splitlines():
        line = raw_line.strip()
        if line and (reason := detect_policy_block_reason(line)):
            return reason
    return ""


def _emit_policy_circuit_breaker_alert(
    *,
    check: str,
    sample_id: str,
    reason: str,
    redact_fn: Callable[[str], str],
) -> None:
    """Write a prominent, redacted, prose-free policy circuit-breaker alert to stderr."""
    sys.stderr.write(
        f"[POLICY_CIRCUIT_BREAKER] ABORTED check={redact_fn(check)} "
        f"sample={redact_fn(sample_id)} reason={redact_fn(reason)} "
        "— stopping remaining live E2E checks immediately\n"
    )


def _build_c1_doctor_detail(
    *,
    doc_ok: bool,
    doc_timed_out: bool,
    doc_rc: int | None,
    doc_offline_timeout: float,
    doc_stdout: str,
    doc_stderr: str,
    ping_timed_out: bool,
    ping_rc: int | None,
    doc_ping_timeout: float,
    ping_stdout: str,
    ping_stderr: str,
    ping_probe_count: int,
    ping_verified: bool,
    doc_leaked: bool,
    host_note: str,
    redact_fn: Callable[[str], str],
) -> str:
    offline_summary = (
        f"TIMEOUT({doc_offline_timeout:.1f}s)" if doc_timed_out else str(doc_rc)
    )
    ping_summary = (
        f"TIMEOUT({doc_ping_timeout:.1f}s)" if ping_timed_out else str(ping_rc)
    )
    base = (
        f"offline_rc={offline_summary}, ping_rc={ping_summary}"
        f"(probes={ping_probe_count},ok={ping_verified},budget={doc_ping_timeout:.1f}s), "
        f"zero_secret_leak={not doc_leaked}, {host_note}"
    )
    if doc_ok:
        return base
    if doc_leaked:
        return f"{base}; secret leak detected; raw output suppressed"
    failure_parts: list[str] = []
    if doc_timed_out or doc_rc != 0:
        off_fail = _format_c1_failures(doc_stdout, doc_stderr, redact_fn=redact_fn)
        if off_fail:
            failure_parts.append(f"offline_fail=[{off_fail}]")
    if ping_timed_out or ping_rc != 0 or not ping_verified:
        ping_fail = _format_c1_failures(ping_stdout, ping_stderr, redact_fn=redact_fn)
        if ping_fail:
            failure_parts.append(f"ping_fail=[{ping_fail}]")
    if not failure_parts:
        return base
    return f"{base}; {'; '.join(failure_parts)}"


DEFAULT_UTTERANCE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "U1",
        "name": "cold_ident",
        "tts_text": "帮我看一下 refiner 点 p y 里面的 Session Tracker 缓存分块逻辑有没有边界遗漏",
        "expect_substrings": ("refiner.py",),
        "is_question": False,
        "is_correction": False,
        "probe_phrases": ("边界遗漏", "缓存分块逻辑"),
    },
    {
        "id": "U2",
        "name": "serial_question",
        "tts_text": "为什么这里的缓存命中率会下降啊，是不是上下文分块被改到了？",
        "expect_substrings": (),
        "is_question": True,
        "is_correction": False,
        "probe_phrases": ("命中率会下降", "分块被改到"),
    },
    {
        "id": "U3",
        "name": "serial_correction",
        "tts_text": "先把超时时间改成三十秒，不对不对改成九十秒，然后跑一遍单测看看结果",
        "expect_substrings": (),
        "is_question": False,
        "is_correction": True,
        "probe_phrases": ("不对不对", "看看结果"),
    },
)

NON_GIT_UTTERANCE_SPEC: dict[str, Any] = {
    "id": "NG1",
    "name": "non_git_shallow_ident",
    "tts_text": "请对照 custom widget spec 点 m d 核对一下第四季度预算方案字段",
    "expect_substrings": ("custom_widget_spec.md",),
    "probe_phrases": ("第四季度预算方案", "核对一下"),
}


def _strip_fast_env(raw_env: Mapping[str, str]) -> dict[str, str]:
    clean = dict(raw_env)
    for k in list(clean.keys()):
        ku = k.upper()
        if "FAST" in ku and ("CODEX" in ku or "OPENAI" in ku or "VOICE" in ku):
            clean.pop(k, None)
    return clean


def _resolve_powershell_bin(env: Mapping[str, str]) -> str:
    resolver = getattr(platform_wsl, "resolve_powershell_exe", None)
    if callable(resolver):
        cand = str(resolver(env) or "").strip()
        if cand and os.path.isfile(cand):
            return cand
    if os.path.isfile(platform_wsl.POWERSHELL_EXE):
        return platform_wsl.POWERSHELL_EXE
    found = shutil.which("powershell.exe", path=env.get("PATH"))
    if found:
        return found
    raise RuntimeError("powershell.exe not found on WSL2 host")


def _atomic_write_0600(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    closed = False
    try:
        os.fchmod(fd, 0o600)
        fobj = os.fdopen(fd, "wb")
        closed = True
        with fobj as f:
            f.write(data)
            f.flush()
        os.replace(str(tmp), str(target))
    except Exception:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _synthesize_speech_wav_bytes(text: str, env: Mapping[str, str], audio_cfg: AudioConfig) -> bytes:
    """Synthesize real spoken audio via built-in OS TTS (WSL2 System.Speech or macOS `say`) -> 16kHz mono PCM WAV."""
    raw_audio: bytes = b""
    if sys.platform == "darwin":
        say_bin = "/usr/bin/say" if os.path.isfile("/usr/bin/say") else (shutil.which("say") or "")
        if not say_bin:
            raise RuntimeError("macOS /usr/bin/say not available for TTS synthesis; pass --wav explicitly")
        with tempfile.TemporaryDirectory(prefix="avi-say-") as td:
            aiff_p = Path(td) / "utterance.aiff"
            voices_p = subprocess.run(
                [say_bin, "-v", "?"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            chosen_voice = ""
            for v_cand in ("Tingting", "Meijia", "Sinji"):
                if v_cand.lower() in (voices_p.stdout or "").lower():
                    chosen_voice = v_cand
                    break
            if not chosen_voice:
                for ln in (voices_p.stdout or "").splitlines():
                    if "zh_cn" in ln.lower() or "zh-cn" in ln.lower():
                        chosen_voice = ln.split()[0]
                        break
            cmd = [say_bin, *(["-v", chosen_voice] if chosen_voice else []), "-o", str(aiff_p), text]
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if proc.returncode != 0 or not aiff_p.is_file():
                raise RuntimeError(f"macOS say failed (rc={proc.returncode}): {proc.stderr.strip()}")
            raw_audio = aiff_p.read_bytes()
    elif platform_wsl.is_wsl(env):
        ps_exe = _resolve_powershell_bin(env)
        b64_txt = base64.b64encode(text.encode("utf-8")).decode("ascii")
        ps_cmd = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
            "Add-Type -AssemblyName System.Speech\n"
            f'$txt = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("{b64_txt}"))\n'
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
            "foreach ($v in $s.GetInstalledVoices()) {\n"
            '  if ($v.VoiceInfo.Culture.Name -eq "zh-CN" -or $v.VoiceInfo.Name -match "Huihui|Yaoyao|Xiaoxiao|Kangkang") {\n'
            "    $s.SelectVoice($v.VoiceInfo.Name)\n"
            "    break\n"
            "  }\n"
            "}\n"
            "$s.Rate = 0\n"
            "$ms = New-Object System.IO.MemoryStream\n"
            "try {\n"
            "  $s.SetOutputToWaveStream($ms)\n"
            "  $s.Speak($txt)\n"
            "  $s.SetOutputToNull()\n"
            '  [Console]::Out.WriteLine("WAVB64:" + [Convert]::ToBase64String($ms.ToArray()))\n'
            "} finally {\n"
            "  $ms.Dispose()\n"
            "  $s.Dispose()\n"
            "}\n"
        )
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Sta", "-Command", ps_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"WSL2 System.Speech TTS failed (rc={proc.returncode}): {proc.stderr.strip()[:200]}")
        b64_lines = [ln[7:].strip() for ln in proc.stdout.splitlines() if ln.startswith("WAVB64:")]
        if not b64_lines or not b64_lines[-1]:
            raise RuntimeError("WSL2 System.Speech TTS produced empty WAV stream")
        raw_audio = base64.b64decode(b64_lines[-1])
    else:
        raise RuntimeError("No built-in OS TTS backend on pure non-WSL Linux; pass --wav <path> explicitly")

    pcm16 = decode_to_16k_mono_pcm(raw_audio)
    wav16 = pack_pcm16_mono_wav(pcm16)
    gate = process_wav(wav16, audio_cfg)
    if not gate.passed or gate.all_zero or gate.duration_sec < 0.6:
        raise RuntimeError(
            f"Synthesized TTS WAV failed audio gate (passed={gate.passed}, reason={gate.reason}, dur={gate.duration_sec:.2f}s)"
        )
    return wav16


def _prepare_cached_tts_item(
    spec: Mapping[str, Any],
    *,
    cache_dir: Path,
    refresh_tts: bool,
    env: Mapping[str, str],
    audio_cfg: AudioConfig,
) -> dict[str, Any]:
    tts_txt = str(spec["tts_text"])
    digest = hashlib.sha256(f"v1:{sys.platform}:{tts_txt}".encode("utf-8")).hexdigest()[:16]
    wav_p = cache_dir / f"tts-{str(spec['id']).lower()}-{digest}.wav"
    reused = False
    gate_dur = 0.0
    if not refresh_tts and wav_p.is_file() and not wav_p.is_symlink():
        try:
            os.chmod(wav_p, 0o600)
            gate = process_wav(wav_p, audio_cfg)
            if gate.passed and not gate.all_zero and gate.duration_sec >= 0.6:
                reused = True
                gate_dur = gate.duration_sec
        except Exception:
            reused = False
    if not reused:
        wav_bytes = _synthesize_speech_wav_bytes(tts_txt, env, audio_cfg)
        _atomic_write_0600(wav_p, wav_bytes)
        gate = process_wav(wav_p, audio_cfg)
        gate_dur = gate.duration_sec
    return {
        **spec,
        "wav_path": wav_p,
        "duration_sec": round(gate_dur, 2),
        "cached_wav": reused,
    }


def _prepare_utterance_wavs(
    *,
    wav_arg: str,
    refresh_tts: bool,
    env: Mapping[str, str],
    audio_cfg: AudioConfig,
) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    """Return ``(items, non_git_item, used_custom_wav)`` where each item has ``spec`` + ``wav_path`` + ``duration_sec``."""
    if wav_arg.strip():
        raw_paths = [Path(p.strip()).expanduser().resolve() for p in wav_arg.split(",") if p.strip()]
        for p in raw_paths:
            if not p.is_file():
                raise RuntimeError(f"--wav file not found: {p}")
        items: list[dict[str, Any]] = []
        for idx in range(3):
            chosen_p = raw_paths[idx % len(raw_paths)]
            gate = process_wav(chosen_p, audio_cfg)
            if not gate.passed:
                raise RuntimeError(f"--wav failed audio gate ({gate.reason}): {chosen_p.name}")
            items.append(
                {
                    "id": f"U{idx + 1}",
                    "name": f"custom_wav_{idx + 1}",
                    "tts_text": f"<external:{chosen_p.name}>",
                    "wav_path": chosen_p,
                    "duration_sec": round(gate.duration_sec, 2),
                    "cached_wav": True,
                    "expect_substrings": (),
                    "is_question": False,
                    "is_correction": False,
                    "probe_phrases": (),
                }
            )
        ng_item = {
            "id": "NG1",
            "name": "custom_non_git_1",
            "tts_text": f"<external:{items[0]['wav_path'].name}>",
            "wav_path": items[0]["wav_path"],
            "duration_sec": items[0]["duration_sec"],
            "cached_wav": True,
            "expect_substrings": (),
            "probe_phrases": (),
        }
        return items, ng_item, True

    home = expand_user_path("~", env=env)
    cache_dir = ensure_secure_dir(home / ".cache" / "agent-voice-input" / "eval-wavs")
    items = [
        _prepare_cached_tts_item(spec, cache_dir=cache_dir, refresh_tts=refresh_tts, env=env, audio_cfg=audio_cfg)
        for spec in DEFAULT_UTTERANCE_SPECS
    ]
    ng_item = _prepare_cached_tts_item(
        NON_GIT_UTTERANCE_SPEC,
        cache_dir=cache_dir,
        refresh_tts=refresh_tts,
        env=env,
        audio_cfg=audio_cfg,
    )
    return items, ng_item, False


def _create_isolated_session(
    rt_dir: Path,
    *,
    tmux_socket: str,
    tmux_pane: str,
    pane_tty: str,
) -> tuple[str, Path]:
    """Build an isolated ~115K multi-chunk Codex root session registered to the isolated tmux pane."""
    sid = "11111111-2222-4333-8444-555555555555"
    rollout = rt_dir / f"rollout-e2e-{sid}.jsonl"
    lines: list[str] = [
        json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(_REPO_ROOT)}})
    ]
    turns = [
        (
            "帮我梳理 src/agent_voice_input/refiner.py 和 SessionTracker 的前缀缓存分块机制。",
            "已核对：SessionTracker.get_refiner_context 通过 chunk_turns_for_refiner 按 50000 字符切分 <session_reference_log> 块，保障多轮连续语音输入命中 cached_input_tokens。\n"
            + ("# e2e context chunk padding for deterministic prefix-cache evaluation\n" * 310),
        ),
        (
            "VoiceInputDaemon 的串行队列和 diag.jsonl 脱敏契约是怎么配合的？",
            "VoiceInputDaemon 在后台 worker 线程按序消费 _utterance_queue，diag.jsonl 以 0600 权限仅记录数值分段耗时与 token 计数，绝不落盘用户口述原文。\n"
            + ("# e2e daemon serial pipeline reference log padding line\n" * 310),
        ),
    ]
    for i in range(5):
        u_txt, a_txt = turns[i % len(turns)]
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": f"[Turn {i + 1}] {u_txt}"}]},
                    },
                },
                ensure_ascii=False,
            )
        )
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "AgentMessage", "content": [{"type": "text", "text": a_txt}]},
                    },
                },
                ensure_ascii=False,
            )
        )
    rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")
    write_session_registry_entry(
        rt_dir,
        cli="codex",
        session_id=sid,
        jsonl_path=str(rollout),
        cwd=str(_REPO_ROOT),
        tmux_pane=tmux_pane,
        tmux_socket=tmux_socket,
        tty=pane_tty,
    )
    return sid, rollout


def _append_codex_turn(rollout: Path, turn_num: int, user_text: str, agent_text: str) -> None:
    new_lines = [
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "UserMessage",
                        "content": [{"type": "text", "text": f"[Turn {turn_num}] {user_text}"}],
                    },
                },
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "AgentMessage",
                        "content": [{"type": "text", "text": agent_text}],
                    },
                },
            },
            ensure_ascii=False,
        ),
    ]
    with open(rollout, "a", encoding="utf-8") as f:
        f.write("\n".join(new_lines) + "\n")
        f.flush()


def _create_isolated_non_git_workspace_and_session(
    base_dir: Path,
    rt_dir: Path,
    *,
    tmux_socket: str,
    tmux_pane: str,
    pane_tty: str,
) -> tuple[Path, str, Path]:
    """Create a plain folder without `.git`, populate characteristic shallow files, and register a session."""
    ws_dir = base_dir / "non-git-workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "budget_q4_plan.xlsx").write_bytes(b"PK\x03\x04e2e-placeholder-xlsx")
    (ws_dir / "custom_widget_spec.md").write_text(
        "# Custom Widget Specification\n\nQ4 budget layout fields.\n",
        encoding="utf-8",
    )
    sid = "22222222-3333-4444-8555-666666666666"
    rollout = rt_dir / f"rollout-nongit-{sid}.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(ws_dir)}}) + "\n",
        encoding="utf-8",
    )
    _append_codex_turn(
        rollout,
        1,
        "我们先在这个普通非 Git 文件夹下整理 custom_widget_spec.md 和 budget_q4_plan.xlsx。",
        "收到，已记录当前非 Git 目录下的 custom_widget_spec.md 与 budget_q4_plan.xlsx 结构说明。\n"
        + ("# non-git turn-1 reference padding\n" * 40),
    )
    write_session_registry_entry(
        rt_dir,
        cli="codex",
        session_id=sid,
        jsonl_path=str(rollout),
        cwd=str(ws_dir),
        tmux_pane=tmux_pane,
        tmux_socket=tmux_socket,
        tty=pane_tty,
    )
    return ws_dir, sid, rollout


class HeadlessTmuxPlatform:
    """Headless test PlatformBackend: zero host hotkey/HUD/clipboard touch, real isolated tmux paste."""

    def __init__(
        self,
        *,
        tmux_bin: str,
        tmux_sock_name: str,
        tmux_sock_path: str,
        tmux_pane: str,
        pane_tty: str,
        session_id: str,
        tmux_env: Mapping[str, str],
    ) -> None:
        del tmux_sock_path, pane_tty
        self._tmux_bin = tmux_bin
        self._sock_name = tmux_sock_name
        self._tmux_env = {k: v for k, v in tmux_env.items() if k not in ("TMUX", "TMUX_PANE")}
        self._pane = tmux_pane
        # WindowsTerminal has no outer POSIX window_tty; never spoof a detached tmux pane_tty as a plain terminal TTY.
        self._fg_win = ForegroundWindow(
            hwnd=4242,
            process="WindowsTerminal",
            title=f"codex · avi [codex:#{session_id[:8]}]",
            tty="",
            cwd=str(_REPO_ROOT),
        )
        self._wav_queue: deque[bytes] = deque()
        self._cur_wav: bytes = b""
        self._lock = threading.Lock()
        self._shim_disabled = False
        self.last_shim_error = ""
        self.last_audio_error = ""
        self.hud_events: list[str] = []
        self.delivered_by_seq: dict[int, str] = {}

    def enqueue_wav(self, wav_bytes: bytes) -> None:
        with self._lock:
            self._wav_queue.append(wav_bytes)

    def set_recorder_lost_callback(self, cb: Callable[..., Any] | None) -> None:
        del cb

    def set_recorder_recovered_callback(self, cb: Callable[..., Any] | None) -> None:
        del cb

    def start_event_listener(
        self,
        on_hotkey_event: Callable[[dict[str, Any]], None],
        *,
        stop_evt: threading.Event | None = None,
    ) -> None:
        del on_hotkey_event, stop_evt

    def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
        del window
        return True

    def set_foreground_window(self, win: ForegroundWindow) -> None:
        with self._lock:
            self._fg_win = win

    def get_foreground_window(
        self,
        *,
        hint: ForegroundWindow | None = None,
        deadline: float | None = None,
        cancel_token: Any = None,
    ) -> ForegroundWindow:
        del hint, deadline, cancel_token
        with self._lock:
            return self._fg_win

    def start_recording(
        self,
        runtime_dir: Path,
        *,
        loopback: bool = False,
        seq_id: int | None = None,
        cancel_token: Any = None,
    ) -> None:
        del runtime_dir, loopback, seq_id
        if cancel_token is not None and callable(getattr(cancel_token, "checkpoint", None)):
            cancel_token.checkpoint()
        with self._lock:
            if not self._wav_queue:
                raise RuntimeError("headless wav queue empty")
            self._cur_wav = self._wav_queue.popleft()
        self.last_audio_error = ""

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        del drain
        with self._lock:
            wav, self._cur_wav = self._cur_wav, b""
        return wav, "e2e_mic"

    def cancel_recording(self, *, deadline: float | None = None) -> None:
        del deadline
        with self._lock:
            self._cur_wav = b""

    def switch_to_fallback_audio(self) -> bool:
        return False

    def hud(self, state: str, **kwargs: Any) -> None:
        del kwargs
        with self._lock:
            self.hud_events.append(state)

    def beep(self, kind: str) -> None:
        del kind

    def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kwargs: Any) -> PasteOutcome:
        del target_hwnd
        if callable(is_canc := kwargs.get("is_cancelled")) and is_canc():
            return PasteOutcome(False, False, "cancelled", "tmux")
        if callable(bcw := kwargs.get("before_clipboard_write")):
            bcw()
        if callable(bc := kwargs.get("before_commit")) and not bc():
            return PasteOutcome(False, False, "cancelled", "tmux")
        buf_name = f"avi-e2e-{os.getpid()}-{seq_id}"
        lb = subprocess.run(
            [self._tmux_bin, "-L", self._sock_name, "load-buffer", "-b", buf_name, "-"],
            input=text,
            text=True,
            encoding="utf-8",
            env=self._tmux_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=3.0,
            check=False,
        )
        if lb.returncode != 0:
            return PasteOutcome(False, False, "tmux_load_failed", "tmux")
        pb = subprocess.run(
            [self._tmux_bin, "-L", self._sock_name, "paste-buffer", "-d", "-p", "-b", buf_name, "-t", self._pane],
            stdin=subprocess.DEVNULL,
            env=self._tmux_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=3.0,
            check=False,
        )
        if pb.returncode != 0:
            return PasteOutcome(False, False, "tmux_paste_failed", "tmux")
        subprocess.run(
            [self._tmux_bin, "-L", self._sock_name, "send-keys", "-t", self._pane, "Enter"],
            stdin=subprocess.DEVNULL,
            env=self._tmux_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        with self._lock:
            self.delivered_by_seq[seq_id] = text
        return PasteOutcome(True, True, "ok", "tmux", used_clipboard_paste=False)

    def close(self, *, deadline: float | None = None) -> None:
        del deadline


class _SharedPolicyAbort:
    """Thread-safe in-process circuit-breaker state shared across E2E live proxies and orchestration."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.tripped: bool = False
        self.stage: str = ""
        self.reason: str = ""

    def trip(self, stage: str, reason: str) -> None:
        if not reason:
            return
        with self._lock:
            if not self.tripped:
                self.tripped = True
                self.stage = stage
                self.reason = reason

    def snapshot(self) -> tuple[bool, str, str]:
        with self._lock:
            return self.tripped, self.stage, self.reason


class _ObservingAsrProxy(BaseAsrProvider):
    """Thin pass-through around the real Stage 1 ASR provider to record draft text & enforce circuit breaker."""

    def __init__(
        self,
        inner: BaseAsrProvider,
        *,
        policy_abort: _SharedPolicyAbort | None = None,
    ) -> None:
        self._inner = inner
        self._policy_abort = policy_abort
        self.provider_name = getattr(inner, "provider_name", "")
        self.single_hop = bool(
            isinstance(inner, (GeminiAudioProvider, ChatAudioAsrProvider))
            or getattr(inner, "single_hop", False)
        )
        self.asr_texts: list[str] = []
        self.last_context: Any = None
        self.fail_error_msg: str = ""
        self._lock = threading.Lock()

    def transcribe(
        self,
        wav_bytes: bytes,
        context: Any = None,
        *,
        is_cancelled: Any = None,
        cancel_token: Any = None,
    ) -> Any:
        with self._lock:
            self.last_context = context
            err_msg = self.fail_error_msg
        if err_msg:
            raise RuntimeError(err_msg)
        eff_is_cancelled = is_cancelled
        if self._policy_abort is not None:
            tripped, _, reason = self._policy_abort.snapshot()
            if tripped:
                raise AsrError(
                    f"E2E policy circuit breaker short-circuit ({reason})",
                    retry_kind="never",
                )
            policy_abort = self._policy_abort
            orig_cancel = is_cancelled

            def _asr_is_cancelled() -> bool:
                return bool(policy_abort.snapshot()[0] or (callable(orig_cancel) and orig_cancel()))

            eff_is_cancelled = _asr_is_cancelled
        try:
            res = self._inner.transcribe(
                wav_bytes,
                context=context,
                is_cancelled=eff_is_cancelled,
                cancel_token=cancel_token,
            )
        except AsrError as exc:
            if self._policy_abort is not None and (p_reason := detect_policy_block_reason(str(exc))):
                self._policy_abort.trip("stage1", p_reason)
            raise
        with self._lock:
            self.asr_texts.append(res.text.strip())
        return res

    def close(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            close_fn()


class _ObservingRefinerProxy:
    """Thin pass-through around Stage 2 refiner that trips & enforces shared policy circuit breaker."""

    def __init__(self, inner: Any, policy_abort: _SharedPolicyAbort) -> None:
        self._inner = inner
        self._policy_abort = policy_abort
        self.provider_name = getattr(inner, "provider_name", "")

    @property
    def cfg(self) -> Any:
        return getattr(self._inner, "cfg", None)

    @cfg.setter
    def cfg(self, value: Any) -> None:
        self._inner.cfg = value

    def prepare_session(self, *args: Any, **kwargs: Any) -> Any:
        fn = getattr(self._inner, "prepare_session", None)
        if callable(fn):
            return fn(*args, **kwargs)
        return None

    def refine(self, draft: Any, *args: Any, **kwargs: Any) -> Any:
        tripped, _, reason = self._policy_abort.snapshot()
        if tripped:
            draft_txt = draft.text if isinstance(draft, AsrResult) else str(draft or "")
            return RefinerResult(
                text=draft_txt,
                provider=self.provider_name or "off",
                model="",
                latency_ms=0,
                used_fallback="policy_circuit_breaker",
                warning=f"E2E policy circuit breaker short-circuit ({reason})",
            )
        policy_abort = self._policy_abort
        orig_cancel = kwargs.get("is_cancelled")

        def _ref_is_cancelled() -> bool:
            return bool(policy_abort.snapshot()[0] or (callable(orig_cancel) and orig_cancel()))

        call_kwargs = dict(kwargs)
        call_kwargs["is_cancelled"] = _ref_is_cancelled
        res = self._inner.refine(draft, *args, **call_kwargs)
        if (
            isinstance(res, RefinerResult)
            and res.used_fallback
            and res.used_fallback not in ("cancelled", "superseded", "single_hop_passthrough")
            and res.warning
            and (p_reason := detect_policy_block_reason(res.warning))
        ):
            self._policy_abort.trip("stage2", p_reason)
        return res

    def close(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            close_fn()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _wait_daemon_idle(rt_dir: Path, expected_results: int, *, timeout_sec: float = 120.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    last_st: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last_st = send_control_command(rt_dir, {"cmd": "status", "history": 50}, timeout_sec=3.0)
        recs = last_st.get("recent_results") or []
        if (
            last_st.get("ok")
            and last_st.get("state") == "idle"
            and int(last_st.get("pending_count") or 0) == 0
            and len(recs) >= expected_results
        ):
            return last_st
        time.sleep(0.12)
    raise TimeoutError(
        f"Daemon did not settle to idle with {expected_results} results within {timeout_sec}s (last={last_st})"
    )


@contextlib.contextmanager
def _install_term_signal_handlers() -> Any:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    sigs: tuple[int, ...] = (
        (signal.SIGTERM, signal.SIGHUP)
        if hasattr(signal, "SIGHUP")
        else (signal.SIGTERM,)
    )
    prev_handlers: dict[int, Any] = {}

    def _handle_term(_signum: int, _frame: Any) -> None:
        for s in sigs:
            try:
                signal.signal(s, signal.SIG_DFL)
            except (OSError, ValueError):
                pass
        raise SystemExit(143)

    for s in sigs:
        prev_handlers[s] = signal.signal(s, _handle_term)
    try:
        yield
    finally:
        for s, prev_h in prev_handlers.items():
            try:
                signal.signal(s, prev_h)
            except (OSError, ValueError):
                pass


def _fmt_cell(text: str, max_chars: int = 160) -> str:
    s = text.replace("|", "\\|").replace("\r", "").replace("\n", " ⏎ ").strip()
    return s if len(s) <= max_chars else (s[:max_chars].rstrip() + " …[truncated]")


def _pane_contains_delivered(fin_txt: str, pane_full: str) -> bool:
    """Verify delivered text landed in tmux pane (handling multiline paragraphs & 2-col CJK wrap padding spaces)."""
    if not fin_txt:
        return False
    if fin_txt in pane_full:
        return True
    fin_norm = "\n".join(ln.strip() for ln in fin_txt.splitlines() if ln.strip())
    if fin_norm and fin_norm in pane_full:
        return True
    fin_compact = "".join(fin_txt.split())
    return bool(fin_compact and fin_compact in "".join(pane_full.split()))


def main(argv: list[str] | None = None) -> int:
    t_suite0 = time.monotonic()
    ap = argparse.ArgumentParser(
        description="Zero-disruption end-to-end live system test suite for agent-voice-input."
    )
    ap.add_argument("--config", help="Optional path to config.toml")
    ap.add_argument("--wav", default="", help="Optional WAV path(s), comma-separated (default: auto OS TTS cache)")
    ap.add_argument("--refresh-tts", action="store_true", help="Regenerate cached TTS WAV samples")
    ap.add_argument("--saved-limit", type=int, default=2, help="Max saved real recordings from host cache to replay (default: 2; 0 skips)")
    ap.add_argument("--skip-fault-check", action="store_true", help="Skip lightweight fault-injection & failed/ staging check")
    ap.add_argument("--json", action="store_true", help="Emit redacted JSON summary instead of Markdown")
    ap.add_argument("--out", default="", help="Optional 0600 file path to write report")
    args = ap.parse_args(argv)

    cfg, raw_env = load_config(config_path=args.config or None)
    cfg = dataclasses.replace(cfg, refiner=_replace_refiner_cfg(cfg.refiner, fast=False))
    clean_env = _strip_fast_env(raw_env)
    host_snap = resolve_pipeline_snapshot(cfg, env=clean_env)
    creds = host_snap.creds
    host_pipe = host_snap.explain(cfg, clean_env)
    real_secrets = [s for s in creds.all_secret_values() if s and len(s) >= 4]
    canary_secret = f"canary-{uuid.uuid4().hex}"
    clean_env["AVI_E2E_CANARY_TOKEN"] = canary_secret
    all_secrets = [*real_secrets, canary_secret]
    redact_fn = lambda s: redact_secrets(str(s), clean_env, cfg=cfg, extra_secrets=all_secrets)

    tmux_bin = _tmux.resolve_tmux_bin(clean_env)
    if not tmux_bin:
        raise RuntimeError("tmux binary not found; required for isolated pane delivery verification")

    checks: list[dict[str, Any]] = []
    utterance_reports: list[dict[str, Any]] = []
    saved_replay_reports: list[dict[str, Any]] = []
    private_replay_prose: list[str] = []
    policy_abort: dict[str, Any] = {"tripped": False, "check": "", "sample_id": "", "reason": ""}

    def _trip_policy_abort(check_id: str, sample_id: str, reason: str) -> None:
        if not policy_abort["tripped"]:
            policy_abort.update(
                {"tripped": True, "check": check_id, "sample_id": sample_id, "reason": reason}
            )
            _emit_policy_circuit_breaker_alert(
                check=check_id, sample_id=sample_id, reason=reason, redact_fn=redact_fn
            )
    host_daemon_info: dict[str, Any] = {"online": False, "shim_ok": None}
    saved_limit = max(0, int(args.saved_limit))
    host_rec_dir = resolve_archive_audio_dir(raw_env, create=False)
    host_saved_all = list_saved_recordings(host_rec_dir) if saved_limit > 0 else []
    host_saved_selected = host_saved_all[:saved_limit]
    host_replay_status = ""

    # Read-only check of optional host main daemon (never mutates it)
    host_rt = get_runtime_dir(raw_env, create=False)
    if (host_rt / "control.sock").exists():
        try:
            hst = send_control_command(host_rt, {"cmd": "status"}, timeout_sec=0.5)
            if hst.get("ok"):
                host_daemon_info = {
                    "online": True,
                    "state": hst.get("state"),
                    "shim_ok": hst.get("shim_ok"),
                }
        except Exception:
            pass

    utterance_items, non_git_item, used_custom_wav = _prepare_utterance_wavs(
        wav_arg=args.wav,
        refresh_tts=args.refresh_tts,
        env=clean_env,
        audio_cfg=cfg.audio,
    )

    sock_name = f"avi-e2e-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    tmux_clean_env = {k: v for k, v in clean_env.items() if k not in ("TMUX", "TMUX_PANE")}

    with _install_term_signal_handlers(), tempfile.TemporaryDirectory(prefix="avi-e2e-") as td:
        rt_dir = ensure_secure_dir(Path(td) / "rt")
        iso_cache_dir = ensure_secure_dir(Path(td) / "cache")
        iso_home = ensure_secure_dir(Path(td) / "app-home")
        e2e_env = dict(tmux_clean_env)
        e2e_env["AGENT_VOICE_INPUT_HOME"] = str(iso_home)
        if cfg.config_path:
            e2e_env["AGENT_VOICE_INPUT_CONFIG"] = str(cfg.config_path)
        e2e_env["AGENT_VOICE_INPUT_RUNTIME_DIR"] = str(rt_dir)
        e2e_env["XDG_CACHE_HOME"] = str(iso_cache_dir)
        prev_pp = e2e_env.get("PYTHONPATH", "")
        e2e_env["PYTHONPATH"] = f"{_SRC_ROOT}{os.pathsep}{prev_pp}" if prev_pp else str(_SRC_ROOT)

        cfg, doctor_extra_args, chatgpt_block_msg = _prepare_isolated_e2e_refiner_guard(
            cfg=cfg,
            creds=creds,
            host_pipe=host_pipe,
            e2e_env=e2e_env,
        )
        if chatgpt_block_msg:
            print(chatgpt_block_msg, file=sys.stderr)
            if args.json:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": chatgpt_block_msg,
                            "checks": [],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            return 1

        # Mount host personal hotwords read-only (symlink dir or copy personal.txt) into isolated app-home
        host_hw_path = resolve_personal_hotwords_path(raw_env)
        if host_hw_path is not None:
            host_hw_dir = host_hw_path.parent
            iso_hw_dir = iso_home / "hotwords"
            if host_hw_dir.is_dir():
                try:
                    os.symlink(host_hw_dir.resolve(), iso_hw_dir)
                except OSError:
                    ensure_secure_dir(iso_hw_dir)
                    if host_hw_path.is_file() and not host_hw_path.is_symlink():
                        shutil.copy2(host_hw_path, iso_hw_dir / "personal.txt")
                        os.chmod(iso_hw_dir / "personal.txt", 0o600)

        # Subcheck 1: CLI `doctor` (offline) + `doctor --ping` (live endpoint connectivity & auth)
        t_doc0 = time.monotonic()
        doc_offline_timeout, doc_ping_timeout = _compute_c1_doctor_timeouts(cfg)
        doc_rc, doc_stdout, doc_stderr, doc_timed_out = _run_c1_doctor_cmd(
            [sys.executable, str(_REPO_ROOT / "bin" / "agent-voice-input"), "doctor", *doctor_extra_args],
            env=e2e_env,
            timeout=doc_offline_timeout,
        )
        ping_rc, ping_stdout, ping_stderr, ping_timed_out = _run_c1_doctor_cmd(
            [sys.executable, str(_REPO_ROOT / "bin" / "agent-voice-input"), "doctor", "--ping", *doctor_extra_args],
            env=e2e_env,
            timeout=doc_ping_timeout,
        )
        doc_ms = max(0, int(round((time.monotonic() - t_doc0) * 1000)))
        ping_out = ping_stdout + "\n" + ping_stderr
        doc_combined = doc_stdout + "\n" + doc_stderr + "\n" + ping_out
        doc_leaked = any(sec in doc_combined for sec in all_secrets)
        ping_lines = [ln.strip() for ln in ping_stdout.splitlines() if ln.strip().startswith("[ping]")]
        ping_verified = (
            (not ping_timed_out)
            and ping_rc == 0
            and len(ping_lines) >= 1
            and all("FAIL" not in ln for ln in ping_lines)
        )
        c1_policy = (
            _detect_c1_ping_policy_block(ping_stdout, ping_stderr)
            if (not ping_verified or ping_rc != 0 or bool(ping_stderr.strip()))
            else ""
        )
        doc_ok = (not doc_timed_out) and (doc_rc == 0) and ping_verified and (not doc_leaked) and (not c1_policy)
        host_note = (
            f"host_daemon=ONLINE(shim_ok={host_daemon_info['shim_ok']})"
            if host_daemon_info["online"]
            else "host_daemon=OFFLINE(untouched)"
        )
        doc_detail = _build_c1_doctor_detail(
            doc_ok=doc_ok,
            doc_timed_out=doc_timed_out,
            doc_rc=doc_rc,
            doc_offline_timeout=doc_offline_timeout,
            doc_stdout=doc_stdout,
            doc_stderr=doc_stderr,
            ping_timed_out=ping_timed_out,
            ping_rc=ping_rc,
            doc_ping_timeout=doc_ping_timeout,
            ping_stdout=ping_stdout,
            ping_stderr=ping_stderr,
            ping_probe_count=len(ping_lines),
            ping_verified=ping_verified,
            doc_leaked=doc_leaked,
            host_note=host_note,
            redact_fn=redact_fn,
        )
        if c1_policy:
            doc_detail = f"{doc_detail}; policy_circuit_breaker={c1_policy}"
        checks.append(
            {
                "id": "C1_doctor",
                "ok": doc_ok,
                "elapsed_ms": doc_ms,
                "detail": doc_detail,
            }
        )
        if c1_policy:
            _trip_policy_abort("C1_doctor", "doctor_ping", c1_policy)

        # Start isolated tmux server + daemon (skipped immediately if C1 tripped policy circuit breaker)
        daemon: VoiceInputDaemon | None = None
        daemon_thr: threading.Thread | None = None
        asr_proxy: _ObservingAsrProxy | None = None
        refiner: Any = None
        tracker: SessionTracker | None = None
        shared_policy_abort = _SharedPolicyAbort()
        tmux_sock_path = ""
        tmux_started = False
        try:
            if policy_abort["tripped"]:
                raise _PolicyAbortStop()
            ns = subprocess.run(
                [tmux_bin, "-L", sock_name, "-f", "/dev/null", "new-session", "-d", "-s", "e2e", "-x", "200", "-y", "50", "sh", "-c", "stty -icanon; exec cat >/dev/null"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=tmux_clean_env,
                timeout=5.0,
                check=False,
            )
            if ns.returncode != 0:
                raise RuntimeError(f"Failed to start isolated tmux server: {ns.stderr.strip()}")
            tmux_started = True

            dm = subprocess.run(
                [tmux_bin, "-L", sock_name, "display-message", "-p", "-t", "e2e:0.0", "#{socket_path}\x1f#{pane_id}\x1f#{pane_tty}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=tmux_clean_env,
                timeout=3.0,
                check=True,
            )
            tmux_sock_path, pane_id, pane_tty = dm.stdout.strip().split("\x1f", 2)

            sid, _rollout = _create_isolated_session(
                rt_dir,
                tmux_socket=tmux_sock_path,
                tmux_pane=pane_id,
                pane_tty=pane_tty,
            )
            subprocess.run(
                [tmux_bin, "-L", sock_name, "select-pane", "-t", pane_id, "-T", f"codex · avi [#{sid[:8]}]"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=tmux_clean_env,
                timeout=2.0,
                check=False,
            )

            platform = HeadlessTmuxPlatform(
                tmux_bin=tmux_bin,
                tmux_sock_name=sock_name,
                tmux_sock_path=tmux_sock_path,
                tmux_pane=pane_id,
                pane_tty=pane_tty,
                session_id=sid,
                tmux_env=tmux_clean_env,
            )
            for item in utterance_items:
                platform.enqueue_wav(Path(item["wav_path"]).read_bytes())

            home = expand_user_path("~", env=e2e_env)
            tracker = SessionTracker(
                home_dir=home,
                env=e2e_env,
                runtime_dir=rt_dir,
                proc_root=rt_dir / "no_proc",
                tmux_socket=tmux_sock_path,
            )
            real_asr = create_asr_provider(cfg, creds, env=e2e_env)
            asr_proxy = _ObservingAsrProxy(real_asr, policy_abort=shared_policy_abort)
            e2e_ref_prov = resolve_pipeline_snapshot(cfg, creds, e2e_env).provider
            raw_refiner = create_refiner(
                cfg, creds, env=e2e_env, runtime_dir=rt_dir, resolved_provider=e2e_ref_prov
            )
            if (
                not isinstance(raw_refiner, NoopRefiner)
                and type(raw_refiner).__name__ != "_UnavailableRefiner"
                and getattr(raw_refiner, "provider_name", "off") not in ("", "off", "none")
            ):
                refiner = _ObservingRefinerProxy(raw_refiner, shared_policy_abort)
            else:
                refiner = raw_refiner
            expects_stage2 = (
                getattr(refiner, "provider_name", "off") not in ("", "off", "none")
                and (not asr_proxy.single_hop or cfg.refiner.force_on_single_hop)
            )

            daemon_cfg = dataclasses.replace(
                cfg,
                archive=dataclasses.replace(
                    cfg.archive,
                    save_audio=True,
                    audio_max_count=max(10, int(cfg.archive.audio_max_count)),
                ),
            )
            daemon = VoiceInputDaemon(
                daemon_cfg,
                env=e2e_env,
                runtime_dir=rt_dir,
                platform=platform,
                asr_provider=asr_proxy,
                refiner=refiner,
                tracker=tracker,
                paste_settle_sec=0.02,
            )
            daemon_thr = threading.Thread(target=daemon.serve_forever, name="avi-e2e-daemon", daemon=True)
            daemon_thr.start()

            sock_deadline = time.monotonic() + 5.0
            while time.monotonic() < sock_deadline:
                if (rt_dir / "control.sock").exists():
                    try:
                        if send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=0.5).get("ok"):
                            break
                    except Exception:
                        pass
                time.sleep(0.05)
            else:
                raise RuntimeError("Isolated VoiceInputDaemon socket did not become ready")

            # Subcheck 2: Real E2E pipeline (U1 cold+prewarm, then U2+U3 back-to-back serial queue)
            t_e2e0 = time.monotonic()
            debounce_wait = max(0.22, (cfg.hotkey.debounce_ms + 40) / 1000.0)

            # Utterance 1: Cold start + session prewarm + full pipeline
            r1_start = send_control_command(rt_dir, {"cmd": "rec_start"})
            if not r1_start.get("ok"):
                raise RuntimeError(f"U1 rec_start rejected: {r1_start}")
            time.sleep(0.05)
            r1_stop = send_control_command(rt_dir, {"cmd": "rec_stop"})
            if not r1_stop.get("ok"):
                raise RuntimeError(f"U1 rec_stop rejected: {r1_stop}")
            st_after_1 = _wait_daemon_idle(rt_dir, expected_results=1)
            rec1 = next(
                (r for r in (st_after_1.get("recent_results") or []) if int(r.get("seq_id") or 0) == 1),
                {},
            )
            if u1_policy := _detect_record_policy_block(rec1):
                e2e_ms = max(0, int(round((time.monotonic() - t_e2e0) * 1000)))
                u1_item = utterance_items[0]
                u1_asr = asr_proxy.asr_texts[0] if asr_proxy.asr_texts else ""
                u1_fin = platform.delivered_by_seq.get(1, "")
                utterance_reports.append(
                    {
                        "id": u1_item["id"],
                        "name": u1_item["name"],
                        "seq_id": 1,
                        "ok": False,
                        "issues": [f"policy_blocked({u1_policy})"],
                        "audio_sec": rec1.get("raw_audio_sec", u1_item["duration_sec"]),
                        "sync_ms": int(rec1.get("sync_ms") or 0),
                        "asr_ms": int(rec1.get("asr_ms") or 0),
                        "refine_init_ms": int(rec1.get("refine_init_ms") or 0),
                        "refine_ms": int(rec1.get("refine_ms") or 0),
                        "deliver_ms": int(rec1.get("deliver_ms") or 0),
                        "total_ms": int(rec1.get("total_ms") or 0),
                        "ctx_chunks": int(rec1.get("ctx_chunks") or 0),
                        "ctx_chars": int(rec1.get("ctx_chars") or 0),
                        "input_tokens": rec1.get("input_tokens"),
                        "cached_input_tokens": rec1.get("cached_input_tokens"),
                        "cache_hit_pct": None,
                        "asr_text": (
                            f"<redacted external wav: {len(u1_asr)} chars>"
                            if used_custom_wav
                            else redact_fn(u1_asr)
                        ),
                        "refined_text": (
                            f"<redacted external wav: {len(u1_fin)} chars>"
                            if used_custom_wav
                            else redact_fn(u1_fin)
                        ),
                        "tmux_line": "",
                    }
                )
                checks.append(
                    {
                        "id": "C2_serial_e2e_tmux",
                        "ok": False,
                        "elapsed_ms": e2e_ms,
                        "detail": f"utterances=1/3, policy_circuit_breaker={u1_policy} @ {u1_item['id']} (skipped U2,U3)",
                    }
                )
                _trip_policy_abort("C2_serial_e2e_tmux", str(u1_item["id"]), u1_policy)
                raise _PolicyAbortStop()

            # Utterance 2 & 3: Back-to-back serial pipeline queueing!
            time.sleep(debounce_wait)
            r2_start = send_control_command(rt_dir, {"cmd": "rec_start"})
            if not r2_start.get("ok"):
                raise RuntimeError(f"U2 rec_start rejected: {r2_start}")
            time.sleep(0.05)
            r2_stop = send_control_command(rt_dir, {"cmd": "rec_stop"})
            if not r2_stop.get("ok"):
                raise RuntimeError(f"U2 rec_stop rejected: {r2_stop}")

            # Immediately start & stop U3 while U2 is still running in the background worker,
            # UNLESS U2 has already tripped the policy circuit breaker.
            time.sleep(debounce_wait)
            st_mid = send_control_command(rt_dir, {"cmd": "status", "history": 50}, timeout_sec=2.0)
            rec2_mid = next(
                (r for r in (st_mid.get("recent_results") or []) if int(r.get("seq_id") or 0) == 2),
                {},
            )
            u2_mid_policy = _detect_record_policy_block(rec2_mid)
            if not u2_mid_policy:
                shared_tripped, _, shared_reason = shared_policy_abort.snapshot()
                if shared_tripped:
                    u2_mid_policy = shared_reason
            if u2_mid_policy:
                shared_policy_abort.trip("c2_u2", u2_mid_policy)
                st_after_2 = _wait_daemon_idle(rt_dir, expected_results=2)
                e2e_ms = max(0, int(round((time.monotonic() - t_e2e0) * 1000)))
                recs_2 = {
                    int(r["seq_id"]): r
                    for r in (st_after_2.get("recent_results") or [])
                    if int(r.get("seq_id") or 0) in (1, 2)
                }
                for idx_u in (1, 2):
                    u_item = utterance_items[idx_u - 1]
                    u_rec = recs_2.get(idx_u, {})
                    u_asr = asr_proxy.asr_texts[idx_u - 1] if (idx_u - 1) < len(asr_proxy.asr_texts) else ""
                    u_fin = platform.delivered_by_seq.get(idx_u, "")
                    u_pol = _detect_record_policy_block(u_rec) or (u2_mid_policy if idx_u == 2 else "")
                    utterance_reports.append(
                        {
                            "id": u_item["id"],
                            "name": u_item["name"],
                            "seq_id": idx_u,
                            "ok": (not bool(u_pol)) and bool(u_rec.get("ok")),
                            "issues": [f"policy_blocked({u_pol})"] if u_pol else [],
                            "audio_sec": u_rec.get("raw_audio_sec", u_item["duration_sec"]),
                            "sync_ms": int(u_rec.get("sync_ms") or 0),
                            "asr_ms": int(u_rec.get("asr_ms") or 0),
                            "refine_init_ms": int(u_rec.get("refine_init_ms") or 0),
                            "refine_ms": int(u_rec.get("refine_ms") or 0),
                            "deliver_ms": int(u_rec.get("deliver_ms") or 0),
                            "total_ms": int(u_rec.get("total_ms") or 0),
                            "ctx_chunks": int(u_rec.get("ctx_chunks") or 0),
                            "ctx_chars": int(u_rec.get("ctx_chars") or 0),
                            "input_tokens": u_rec.get("input_tokens"),
                            "cached_input_tokens": u_rec.get("cached_input_tokens"),
                            "cache_hit_pct": None,
                            "asr_text": (
                                f"<redacted external wav: {len(u_asr)} chars>"
                                if used_custom_wav
                                else redact_fn(u_asr)
                            ),
                            "refined_text": (
                                f"<redacted external wav: {len(u_fin)} chars>"
                                if used_custom_wav
                                else redact_fn(u_fin)
                            ),
                            "tmux_line": "",
                        }
                    )
                u2_item = utterance_items[1]
                checks.append(
                    {
                        "id": "C2_serial_e2e_tmux",
                        "ok": False,
                        "elapsed_ms": e2e_ms,
                        "detail": f"utterances=2/3, policy_circuit_breaker={u2_mid_policy} @ {u2_item['id']} (skipped U3)",
                    }
                )
                _trip_policy_abort("C2_serial_e2e_tmux", str(u2_item["id"]), u2_mid_policy)
                raise _PolicyAbortStop()

            r3_start = send_control_command(rt_dir, {"cmd": "rec_start"})
            if not r3_start.get("ok"):
                raise RuntimeError(f"U3 rec_start rejected: {r3_start}")
            time.sleep(0.05)
            r3_stop = send_control_command(rt_dir, {"cmd": "rec_stop"})
            if not r3_stop.get("ok"):
                raise RuntimeError(f"U3 rec_stop rejected: {r3_stop}")
            st_queued = send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=2.0)
            peak_pending = max(
                int(st_mid.get("pending_count") or 0),
                int(st_queued.get("pending_count") or 0),
            )

            st_after_3 = _wait_daemon_idle(rt_dir, expected_results=3)
            e2e_ms = max(0, int(round((time.monotonic() - t_e2e0) * 1000)))

            # Read back real terminal text from isolated tmux pane
            time.sleep(0.08)
            cap = subprocess.run(
                [tmux_bin, "-L", sock_name, "capture-pane", "-p", "-J", "-S", "-", "-t", pane_id],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=tmux_clean_env,
                timeout=3.0,
                check=True,
            )
            pane_lines = [ln.strip() for ln in cap.stdout.splitlines() if ln.strip()]
            pane_full = "\n".join(pane_lines)
            pane_compact = "".join(pane_full.split())

            recs_3 = [r for r in (st_after_3.get("recent_results") or []) if int(r.get("seq_id") or 0) in (1, 2, 3)]
            recs_by_seq = {int(r["seq_id"]): r for r in recs_3}

            e2e_issues: list[str] = []
            warm_cache_hits: list[float] = []
            last_compact_pos = -1

            for idx, item in enumerate(utterance_items, start=1):
                rec = recs_by_seq.get(idx, {})
                asr_txt = asr_proxy.asr_texts[idx - 1] if (idx - 1) < len(asr_proxy.asr_texts) else ""
                fin_txt = platform.delivered_by_seq.get(idx, "")
                fin_norm = "\n".join(ln.strip() for ln in fin_txt.splitlines() if ln.strip())
                fin_compact = "".join(fin_txt.split())
                matched_pane_line = next((ln for ln in pane_lines if fin_txt and fin_txt in ln), "")
                if not matched_pane_line and fin_norm and fin_norm in pane_full:
                    matched_pane_line = fin_norm
                elif not matched_pane_line and fin_compact and fin_compact in pane_compact:
                    matched_pane_line = next((ln for ln in pane_lines if fin_compact in "".join(ln.split())), fin_norm)
                row_issues: list[str] = []

                if u_policy := _detect_record_policy_block(rec):
                    row_issues.append(f"policy_blocked({u_policy})")
                    _trip_policy_abort("C2_serial_e2e_tmux", str(item["id"]), u_policy)

                if not rec.get("ok"):
                    row_issues.append(f"ok=False({rec.get('skipped_reason') or rec.get('error')})")
                if not rec.get("pasted"):
                    row_issues.append("pasted=False")
                if int(rec.get("asr_ms") or 0) <= 0:
                    row_issues.append("asr_ms<=0")
                if int(rec.get("ctx_chunks") or 0) < 2 or int(rec.get("ctx_chars") or 0) < 50_000:
                    row_issues.append(f"ctx_low({rec.get('ctx_chunks')}/{rec.get('ctx_chars')})")

                in_tok = rec.get("input_tokens")
                c_tok = rec.get("cached_input_tokens")
                hit_pct = (100.0 * c_tok / in_tok) if (isinstance(in_tok, int) and in_tok > 0 and isinstance(c_tok, int)) else None
                if expects_stage2:
                    if int(rec.get("refine_ms") or 0) <= 0:
                        row_issues.append("refine_ms<=0")
                    if not isinstance(in_tok, int) or in_tok <= 0:
                        row_issues.append("input_tokens<=0")
                    if rec.get("refiner_fallback"):
                        row_issues.append(f"fallback={rec.get('refiner_fallback')}")
                    if idx >= 2 and hit_pct is not None:
                        warm_cache_hits.append(hit_pct)

                if not _pane_contains_delivered(fin_txt, pane_full):
                    row_issues.append("missing_in_tmux_pane")
                elif fin_compact:
                    pos = pane_compact.find(fin_compact, max(0, last_compact_pos))
                    if pos < last_compact_pos:
                        row_issues.append("tmux_order_mismatch")
                    else:
                        last_compact_pos = pos + len(fin_compact)

                if used_custom_wav:
                    for priv_s in (asr_txt, fin_txt):
                        if len(priv_s) >= 6:
                            private_replay_prose.append(priv_s)
                else:
                    for sub in item.get("expect_substrings", ()):
                        if sub.lower() not in fin_txt.lower():
                            row_issues.append(f"missing({sub})")
                    if item.get("is_question"):
                        if ("?" not in fin_txt and "？" not in fin_txt) or len(fin_txt) > len(asr_txt) * 2 + 25:
                            row_issues.append("question_answered")
                    if item.get("is_correction"):
                        if "三十" in fin_txt or "30" in fin_txt or "不对不对" in fin_txt or ("90" not in fin_txt and "九十" not in fin_txt):
                            row_issues.append("correction_unresolved")

                if row_issues:
                    e2e_issues.append(f"{item['id']}:{','.join(row_issues)}")

                utterance_reports.append(
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "seq_id": idx,
                        "ok": not row_issues,
                        "issues": row_issues,
                        "audio_sec": rec.get("raw_audio_sec", item["duration_sec"]),
                        "sync_ms": int(rec.get("sync_ms") or 0),
                        "asr_ms": int(rec.get("asr_ms") or 0),
                        "refine_init_ms": int(rec.get("refine_init_ms") or 0),
                        "refine_ms": int(rec.get("refine_ms") or 0),
                        "deliver_ms": int(rec.get("deliver_ms") or 0),
                        "total_ms": int(rec.get("total_ms") or 0),
                        "ctx_chunks": int(rec.get("ctx_chunks") or 0),
                        "ctx_chars": int(rec.get("ctx_chars") or 0),
                        "input_tokens": in_tok,
                        "cached_input_tokens": c_tok,
                        "cache_hit_pct": round(hit_pct, 1) if hit_pct is not None else None,
                        "asr_text": (
                            f"<redacted external wav: {len(asr_txt)} chars>"
                            if used_custom_wav
                            else redact_fn(asr_txt)
                        ),
                        "refined_text": (
                            f"<redacted external wav: {len(fin_txt)} chars>"
                            if used_custom_wav
                            else redact_fn(fin_txt)
                        ),
                        "tmux_line": (
                            f"<redacted external wav: {len(matched_pane_line)} chars>"
                            if used_custom_wav
                            else redact_fn(matched_pane_line)
                        ),
                    }
                )

            if expects_stage2 and not any(
                isinstance(recs_by_seq.get(i, {}).get("cached_input_tokens"), int)
                and int(recs_by_seq[i]["cached_input_tokens"]) > 0
                for i in (2, 3)
            ):
                e2e_issues.append("warm_cached_input_tokens==0")

            if not policy_abort["tripped"]:
                shared_tripped_c2, _, shared_reason_c2 = shared_policy_abort.snapshot()
                if shared_tripped_c2:
                    _trip_policy_abort("C2_serial_e2e_tmux", "U2", shared_reason_c2)
            warm_hit_note = (
                f"warm_hit_avg={sum(warm_cache_hits) / len(warm_cache_hits):.1f}%"
                if warm_cache_hits
                else "warm_hit=n/a"
            )
            checks.append(
                {
                    "id": "C2_serial_e2e_tmux",
                    "ok": not e2e_issues and not policy_abort["tripped"],
                    "elapsed_ms": e2e_ms,
                    "detail": (
                        f"utterances=3/3, peak_queue_pending={peak_pending}, {warm_hit_note}, "
                        f"tmux_lines={len(pane_lines)}"
                        + (f", issues={'; '.join(e2e_issues)}" if e2e_issues else "")
                    ),
                }
            )
            if policy_abort["tripped"]:
                raise _PolicyAbortStop()

            # Subcheck 5: Isolated MP3 archive roundtrip + optional real saved recordings replay (strict zero-prose privacy!)
            t_mp30 = time.monotonic()
            daemon.wait_pending_archives(timeout_sec=4.0)
            iso_rec_dir = resolve_archive_audio_dir(e2e_env, create=False)
            iso_archived = list_saved_recordings(iso_rec_dir)
            iso_mp3_ok = (
                len(iso_archived) == 3
                and all(p.suffix.lower() == ".mp3" for p in iso_archived)
                and all((os.lstat(p).st_mode & 0o777) == 0o600 for p in iso_archived)
            )
            restored_iso_wav = b""
            if iso_archived:
                try:
                    restored_iso_wav = ensure_16k_mono_s16_wav(iso_archived[0].read_bytes())
                except Exception:
                    restored_iso_wav = b""
            restored_iso_gate = process_wav(restored_iso_wav, cfg.audio) if restored_iso_wav else None
            iso_restore_ok = bool(restored_iso_gate is not None and restored_iso_gate.passed and not restored_iso_gate.all_zero)

            replay_targets: list[tuple[str, str, bytes]] = []
            replay_issues: list[str] = []
            if saved_limit <= 0:
                host_replay_status = "SKIPPED (--saved-limit=0)"
            elif host_saved_selected:
                host_replay_status = f"REPLAYED ({len(host_saved_selected)}/{len(host_saved_all)} host files)"
                for s_idx, sp in enumerate(host_saved_selected, start=1):
                    rep_id = f"S{s_idx}"
                    rep_src = f"host{sp.suffix.lower()}"
                    try:
                        raw_bytes = sp.read_bytes()
                        decoded_wav = ensure_16k_mono_s16_wav(raw_bytes)
                        if len(decoded_wav) <= 44:
                            raise ValueError("empty_wav")
                    except Exception:
                        replay_issues.append(f"{rep_id}:decode_failed")
                        saved_replay_reports.append(
                            {
                                "id": rep_id,
                                "source": rep_src,
                                "seq_id": 0,
                                "ok": False,
                                "issues": ["decode_failed"],
                                "audio_sec": 0.0,
                                "sync_ms": 0,
                                "asr_ms": 0,
                                "refine_init_ms": 0,
                                "refine_ms": 0,
                                "deliver_ms": 0,
                                "total_ms": 0,
                                "ctx_chunks": 0,
                                "ctx_chars": 0,
                                "input_tokens": None,
                                "cached_input_tokens": None,
                                "cache_hit_pct": None,
                                "asr_chars": 0,
                                "final_chars": 0,
                                "tmux_verified": False,
                            }
                        )
                        continue
                    replay_targets.append((rep_id, rep_src, decoded_wav))
            else:
                host_replay_status = "SKIPPED (0 saved recordings yet)"
                if restored_iso_wav:
                    replay_targets.append(("M1", "iso_mp3_roundtrip", restored_iso_wav))

            expected_ok_records = 3
            for rep_id, rep_src, rep_wav_bytes in replay_targets:
                expected_ok_records += 1
                seq_num = expected_ok_records
                platform.enqueue_wav(rep_wav_bytes)
                time.sleep(debounce_wait)
                rs_start = send_control_command(rt_dir, {"cmd": "rec_start", "silent_hud": True})
                time.sleep(0.04)
                rs_stop = send_control_command(rt_dir, {"cmd": "rec_stop", "silent_hud": True})
                st_rep = _wait_daemon_idle(rt_dir, expected_results=seq_num)
                daemon.wait_pending_archives(timeout_sec=2.0)

                time.sleep(0.06)
                cap_rep = subprocess.run(
                    [tmux_bin, "-L", sock_name, "capture-pane", "-p", "-J", "-S", "-", "-t", pane_id],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=tmux_clean_env,
                    timeout=3.0,
                    check=True,
                )
                rep_pane_full = "\n".join(ln.strip() for ln in cap_rep.stdout.splitlines() if ln.strip())
                rec_rep = next(
                    (r for r in (st_rep.get("recent_results") or []) if int(r.get("seq_id") or 0) == seq_num),
                    {},
                )
                rep_asr_txt = asr_proxy.asr_texts[seq_num - 1] if (seq_num - 1) < len(asr_proxy.asr_texts) else ""
                rep_fin_txt = platform.delivered_by_seq.get(seq_num, "")
                for priv_s in (rep_asr_txt, rep_fin_txt):
                    if len(priv_s) >= 6:
                        private_replay_prose.append(priv_s)

                tmux_hit = _pane_contains_delivered(rep_fin_txt, rep_pane_full)
                r_issues: list[str] = []
                rep_policy = _detect_record_policy_block(rec_rep)
                if rep_policy:
                    r_issues.append(f"policy_blocked({rep_policy})")
                if not rs_start.get("ok") or not rs_stop.get("ok"):
                    r_issues.append("trigger_failed")
                if not rec_rep.get("ok"):
                    r_issues.append(f"ok=False({rec_rep.get('skipped_reason') or rec_rep.get('error')})")
                if not rec_rep.get("pasted"):
                    r_issues.append("pasted=False")
                if not tmux_hit:
                    r_issues.append("missing_in_tmux_pane")
                if r_issues:
                    replay_issues.append(f"{rep_id}:{','.join(r_issues)}")

                in_tok_r = rec_rep.get("input_tokens")
                c_tok_r = rec_rep.get("cached_input_tokens")
                hit_pct_r = (
                    round(100.0 * c_tok_r / in_tok_r, 1)
                    if (isinstance(in_tok_r, int) and in_tok_r > 0 and isinstance(c_tok_r, int))
                    else None
                )
                # Strictly numeric-only report entry: NEVER store or print real spoken prose!
                saved_replay_reports.append(
                    {
                        "id": rep_id,
                        "source": rep_src,
                        "seq_id": seq_num,
                        "ok": not r_issues,
                        "issues": r_issues,
                        "audio_sec": float(rec_rep.get("raw_audio_sec") or 0.0),
                        "sync_ms": int(rec_rep.get("sync_ms") or 0),
                        "asr_ms": int(rec_rep.get("asr_ms") or 0),
                        "refine_init_ms": int(rec_rep.get("refine_init_ms") or 0),
                        "refine_ms": int(rec_rep.get("refine_ms") or 0),
                        "deliver_ms": int(rec_rep.get("deliver_ms") or 0),
                        "total_ms": int(rec_rep.get("total_ms") or 0),
                        "ctx_chunks": int(rec_rep.get("ctx_chunks") or 0),
                        "ctx_chars": int(rec_rep.get("ctx_chars") or 0),
                        "input_tokens": in_tok_r,
                        "cached_input_tokens": c_tok_r,
                        "cache_hit_pct": hit_pct_r,
                        "asr_chars": int(rec_rep.get("asr_chars") or len(rep_asr_txt)),
                        "final_chars": int(rec_rep.get("final_chars") or len(rep_fin_txt)),
                        "tmux_verified": tmux_hit,
                    }
                )
                if rep_policy:
                    _trip_policy_abort("C5_mp3_archive_and_saved_replay", rep_id, rep_policy)
                    break

            mp3_ms = max(0, int(round((time.monotonic() - t_mp30) * 1000)))
            mp3_all_ok = bool(iso_mp3_ok and iso_restore_ok and not replay_issues and not policy_abort["tripped"])
            checks.append(
                {
                    "id": "C5_mp3_archive_and_saved_replay",
                    "ok": mp3_all_ok,
                    "elapsed_ms": mp3_ms,
                    "detail": (
                        f"iso_mp3_0600={iso_mp3_ok}(count={len(iso_archived)}), "
                        f"ffmpeg_restore_16k={iso_restore_ok}, host_saved={host_replay_status}"
                        + (f", issues={'; '.join(replay_issues)}" if replay_issues else "")
                    ),
                }
            )
            if policy_abort["tripped"]:
                raise _PolicyAbortStop()

            # Subcheck 6: Non-Git plain folder 2-turn context + SSH foreground crosstalk veto
            t_ctx0 = time.monotonic()
            orig_fg_win = platform.get_foreground_window()
            ctx_iso_issues: list[str] = []
            non_git_dir, ng_sid, ng_rollout = _create_isolated_non_git_workspace_and_session(
                Path(td),
                rt_dir,
                tmux_socket=tmux_sock_path,
                tmux_pane=pane_id,
                pane_tty=pane_tty,
            )
            if (non_git_dir / ".git").exists():
                ctx_iso_issues.append("unexpected_dot_git")

            def _run_daemon_probe_utterance(wav_bytes: bytes) -> tuple[int, dict[str, Any], str, str]:
                nonlocal expected_ok_records
                expected_ok_records += 1
                seq_n = expected_ok_records
                platform.enqueue_wav(wav_bytes)
                time.sleep(debounce_wait)
                p_start = send_control_command(rt_dir, {"cmd": "rec_start", "silent_hud": True})
                time.sleep(0.04)
                p_stop = send_control_command(rt_dir, {"cmd": "rec_stop", "silent_hud": True})
                st_done = _wait_daemon_idle(rt_dir, expected_results=seq_n)
                daemon.wait_pending_archives(timeout_sec=2.0)
                rec_n = next(
                    (r for r in (st_done.get("recent_results") or []) if int(r.get("seq_id") or 0) == seq_n),
                    {},
                )
                if not p_start.get("ok") or not p_stop.get("ok"):
                    rec_n = {**rec_n, "ok": False, "error": "trigger_failed"}
                asr_n = asr_proxy.asr_texts[seq_n - 1] if (seq_n - 1) < len(asr_proxy.asr_texts) else ""
                fin_n = platform.delivered_by_seq.get(seq_n, "")
                return seq_n, rec_n, asr_n, fin_n

            ng1_chars = 0
            ng2_chars = 0
            shallow_extracted = False
            ssh_veto_ok = False
            try:
                # 6a. Non-Git Turn 1 (NG1): bind plain folder session, extract shallow filenames, refine & paste
                subprocess.run(
                    [tmux_bin, "-L", sock_name, "select-pane", "-t", pane_id, "-T", f"codex · non-git-workspace [#{ng_sid[:8]}]"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=tmux_clean_env,
                    timeout=2.0,
                    check=False,
                )
                platform.set_foreground_window(
                    ForegroundWindow(
                        hwnd=5151,
                        process="WindowsTerminal",
                        title=f"codex · non-git-workspace [codex:#{ng_sid[:8]}]",
                        tty="",
                        cwd=str(non_git_dir),
                    )
                )
                ng1_wav = Path(non_git_item["wav_path"]).read_bytes()
                _ng1_seq, rec_ng1, asr_ng1, fin_ng1 = _run_daemon_probe_utterance(ng1_wav)
                for priv_s in (asr_ng1, fin_ng1):
                    if len(priv_s) >= 6:
                        private_replay_prose.append(priv_s)
                if ng1_pol := _detect_record_policy_block(rec_ng1):
                    ctx_iso_issues.append(f"NG1:policy_blocked({ng1_pol})")
                    _trip_policy_abort("C6_non_git_and_ssh_isolation", "NG1", ng1_pol)
                else:
                    # Append a second conversation turn to non-Git rollout and run Non-Git Turn 2 (NG2)
                    _append_codex_turn(
                        ng_rollout,
                        2,
                        "请把 custom_widget_spec.md 里的字段跟 budget_q4_plan.xlsx 对齐。",
                        "已完成字段映射核对，等待下一条语音指令。\n"
                        + ("# non-git turn-2 incremental context growth line\n" * 60),
                    )
                    ng2_wav = Path(utterance_items[1]["wav_path"]).read_bytes()
                    _ng2_seq, rec_ng2, asr_ng2, fin_ng2 = _run_daemon_probe_utterance(ng2_wav)
                    for priv_s in (asr_ng2, fin_ng2):
                        if len(priv_s) >= 6:
                            private_replay_prose.append(priv_s)
                    if ng2_pol := _detect_record_policy_block(rec_ng2):
                        ctx_iso_issues.append(f"NG2:policy_blocked({ng2_pol})")
                        _trip_policy_abort("C6_non_git_and_ssh_isolation", "NG2", ng2_pol)
                    else:
                        ng_session_key = f"codex:{ng_sid}"
                        ng_chunks, ng_git_ctx = tracker.get_refiner_context(ng_session_key)
                        ng_ws_hotwords = tracker.build_workspace_hotwords(str(non_git_dir))
                        shallow_extracted = (
                            "workspace_files (local folder; spelling reference only):" in ng_git_ctx
                            and "budget_q4_plan.xlsx" in ng_git_ctx
                            and "custom_widget_spec.md" in ng_git_ctx
                            and "git_status:" not in ng_git_ctx
                            and "repo_files" not in ng_git_ctx
                            and "budget_q4_plan" in ng_ws_hotwords
                            and "custom_widget_spec" in ng_ws_hotwords
                        )
                        if not rec_ng1.get("ok") or not rec_ng1.get("pasted"):
                            ctx_iso_issues.append("NG1:failed_or_unpasted")
                        if not rec_ng2.get("ok") or not rec_ng2.get("pasted"):
                            ctx_iso_issues.append("NG2:failed_or_unpasted")
                        if rec_ng1.get("session_key") != ng_session_key or rec_ng2.get("session_key") != ng_session_key:
                            ctx_iso_issues.append(
                                f"non_git_session_mismatch({rec_ng1.get('session_key')},{rec_ng2.get('session_key')})"
                            )
                        if not shallow_extracted:
                            ctx_iso_issues.append("non_git_shallow_files_missing")
                        ng1_chars = int(rec_ng1.get("ctx_chars") or 0)
                        ng2_chars = int(rec_ng2.get("ctx_chars") or 0)
                        if expects_stage2 and not (ng2_chars > ng1_chars > 0):
                            ctx_iso_issues.append(f"non_git_multiturn_ctx_not_grown({ng1_chars}->{ng2_chars})")
                        elif not ng_chunks or sum(len(c) for c in ng_chunks) <= 0:
                            ctx_iso_issues.append("non_git_chunks_empty")
                        if not used_custom_wav:
                            for sub in non_git_item.get("expect_substrings", ()):
                                if sub.lower() not in fin_ng1.lower():
                                    ctx_iso_issues.append(f"NG1:missing({sub})")

                        time.sleep(0.06)
                        cap_ng = subprocess.run(
                            [tmux_bin, "-L", sock_name, "capture-pane", "-p", "-J", "-S", "-", "-t", pane_id],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            env=tmux_clean_env,
                            timeout=3.0,
                            check=True,
                        )
                        ng_pane_full = "\n".join(ln.strip() for ln in cap_ng.stdout.splitlines() if ln.strip())
                        if not _pane_contains_delivered(fin_ng1, ng_pane_full) or not _pane_contains_delivered(fin_ng2, ng_pane_full):
                            ctx_iso_issues.append("non_git_missing_in_tmux")

                        # 6b. SSH foreground crosstalk veto while both local Git & non-Git sessions remain live!
                        # Case 1: Terminal SSH prompt title (`ubuntu@prod-bastion.invalid:~`)
                        subprocess.run(
                            [tmux_bin, "-L", sock_name, "select-pane", "-t", pane_id, "-T", "ubuntu@prod-bastion.invalid:~"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            env=tmux_clean_env,
                            timeout=2.0,
                            check=False,
                        )
                        platform.set_foreground_window(
                            ForegroundWindow(
                                hwnd=6161,
                                process="WindowsTerminal",
                                title="ubuntu@prod-bastion.invalid:~",
                                tty="",
                                cwd="",
                            )
                        )
                        _ssh1_seq, rec_ssh1, asr_ssh1, fin_ssh1 = _run_daemon_probe_utterance(ng2_wav)
                        for priv_s in (asr_ssh1, fin_ssh1):
                            if len(priv_s) >= 6:
                                private_replay_prose.append(priv_s)
                        if ssh1_pol := _detect_record_policy_block(rec_ssh1):
                            ctx_iso_issues.append(f"SSH1:policy_blocked({ssh1_pol})")
                            _trip_policy_abort("C6_non_git_and_ssh_isolation", "SSH1", ssh1_pol)
                        else:
                            # Case 2: Dedicated SSH GUI client (`putty.exe`)
                            platform.set_foreground_window(
                                ForegroundWindow(
                                    hwnd=6262,
                                    process="putty.exe",
                                    title="ubuntu@prod-bastion.invalid - PuTTY",
                                )
                            )
                            _ssh2_seq, rec_ssh2, asr_ssh2, fin_ssh2 = _run_daemon_probe_utterance(ng2_wav)
                            for priv_s in (asr_ssh2, fin_ssh2):
                                if len(priv_s) >= 6:
                                    private_replay_prose.append(priv_s)
                            if ssh2_pol := _detect_record_policy_block(rec_ssh2):
                                ctx_iso_issues.append(f"SSH2:policy_blocked({ssh2_pol})")
                                _trip_policy_abort("C6_non_git_and_ssh_isolation", "SSH2", ssh2_pol)
                            else:
                                ssh_veto_ok = (
                                    bool(rec_ssh1.get("ok"))
                                    and bool(rec_ssh2.get("ok"))
                                    and rec_ssh1.get("session_key") == ""
                                    and rec_ssh2.get("session_key") == ""
                                    and int(rec_ssh1.get("ctx_chars") or 0) == 0
                                    and int(rec_ssh2.get("ctx_chars") or 0) == 0
                                    and int(rec_ssh1.get("ctx_chunks") or 0) == 0
                                    and int(rec_ssh2.get("ctx_chunks") or 0) == 0
                                )
                                if not ssh_veto_ok:
                                    ctx_iso_issues.append(
                                        f"ssh_crosstalk_leak(term={rec_ssh1.get('session_key')!r}/{rec_ssh1.get('ctx_chars')},"
                                        f"putty={rec_ssh2.get('session_key')!r}/{rec_ssh2.get('ctx_chars')})"
                                    )
            finally:
                platform.set_foreground_window(orig_fg_win)
                subprocess.run(
                    [tmux_bin, "-L", sock_name, "select-pane", "-t", pane_id, "-T", f"codex · avi [#{sid[:8]}]"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=tmux_clean_env,
                    timeout=2.0,
                    check=False,
                )

            ctx_iso_ms = max(0, int(round((time.monotonic() - t_ctx0) * 1000)))
            checks.append(
                {
                    "id": "C6_non_git_and_ssh_isolation",
                    "ok": not ctx_iso_issues and not policy_abort["tripped"],
                    "elapsed_ms": ctx_iso_ms,
                    "detail": (
                        f"non_git_2turn=({ng1_chars}->{ng2_chars} chars, shallow_files={shallow_extracted}), "
                        f"ssh_veto_terminal_and_putty={ssh_veto_ok}"
                        + (f", issues={'; '.join(ctx_iso_issues)}" if ctx_iso_issues else "")
                    ),
                }
            )
            if policy_abort["tripped"]:
                raise _PolicyAbortStop()

            # Subcheck 8: Cold-start real-host read-only discovery (8a) + isolated 0-turn live E2E (8b)
            t_c8_0 = time.monotonic()
            c8_issues: list[str] = []

            _strip_git_vars = (
                "GIT_DIR",
                "GIT_WORK_TREE",
                "GIT_INDEX_FILE",
                "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_CONFIG_GLOBAL",
                "GIT_CONFIG_SYSTEM",
                "GIT_TEMPLATE_DIR",
            )
            sanitized_git_read_env = {k: v for k, v in clean_env.items() if k not in _strip_git_vars}

            # 8a. Read-only discovery on real host three CLI sources (Codex / Claude / AGY)
            real_home = expand_user_path("~", env=clean_env)
            t_8a_scan1_0 = time.monotonic()
            disc8a_primary = discover_cli_prior_sessions_with_status(
                str(_REPO_ROOT),
                home=real_home,
            )
            t_8a_scan1_ms = max(0, int(round((time.monotonic() - t_8a_scan1_0) * 1000)))
            scan_8a_records: list[str] = [
                f"primary(status={disc8a_primary.status},cands={len(disc8a_primary.candidates)},ms={t_8a_scan1_ms})"
            ]
            disc8a = disc8a_primary
            max_8a_scan_ms = t_8a_scan1_ms
            if not disc8a_primary.candidates and disc8a_primary.status != "complete":
                c8_issues.append(f"8a_primary_empty_non_complete(status={disc8a_primary.status})")

            if not disc8a_primary.candidates:
                gc_proc = subprocess.run(
                    ["git", "-C", str(_REPO_ROOT), "rev-parse", "--git-common-dir"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=sanitized_git_read_env,
                    timeout=5.0,
                    check=False,
                )
                if gc_proc.returncode == 0 and (gc_raw := (gc_proc.stdout or "").strip()):
                    gc_path = Path(gc_raw)
                    if not gc_path.is_absolute():
                        gc_path = (_REPO_ROOT / gc_path).resolve()
                    else:
                        gc_path = gc_path.resolve()
                    main_repo = gc_path.parent
                    if main_repo.is_dir() and main_repo != _REPO_ROOT.resolve():
                        t_8a_scan2_0 = time.monotonic()
                        disc8a_main = discover_cli_prior_sessions_with_status(
                            str(main_repo),
                            home=real_home,
                        )
                        t_8a_scan2_ms = max(0, int(round((time.monotonic() - t_8a_scan2_0) * 1000)))
                        scan_8a_records.append(
                            f"main_repo(status={disc8a_main.status},cands={len(disc8a_main.candidates)},ms={t_8a_scan2_ms})"
                        )
                        disc8a = disc8a_main
                        max_8a_scan_ms = max(max_8a_scan_ms, t_8a_scan2_ms)

            if max_8a_scan_ms >= 1500:
                c8_issues.append(f"8a_slow_scan({max_8a_scan_ms}ms>=1500ms)")

            scans_8a_txt = ";".join(scan_8a_records)
            if disc8a.candidates:
                picked8a, pool8a = select_cold_start_prior_candidate(disc8a.candidates)
                subagent_leaks = 0
                for cand in disc8a.candidates:
                    c_cli = str(cand.get("cli") or "").strip().lower()
                    c_path = str(cand.get("jsonl_path") or "")
                    if not c_path:
                        subagent_leaks += 1
                        continue
                    if c_cli == "agy":
                        if _is_agy_subagent(c_path):
                            subagent_leaks += 1
                    elif c_cli == "codex":
                        ok_root, _rsid, _rcwd = _read_codex_root_meta(c_path)
                        if not ok_root:
                            subagent_leaks += 1
                    elif c_cli == "claude":
                        ok_root, _rsid, _rcwd = _read_claude_root_meta(
                            c_path, allow_empty_or_meta_only=False
                        )
                        if not ok_root:
                            subagent_leaks += 1
                picked_turns = list(picked8a.get("tail_turns") or ()) if picked8a else []
                if not picked8a or not picked_turns:
                    c8_issues.append("8a_empty_picked_tail_turns")
                if subagent_leaks > 0:
                    c8_issues.append(f"8a_subagent_leaks({subagent_leaks})")
                host_8a_summary = (
                    f"host_discovery=OK(cands={len(disc8a.candidates)},pool={len(pool8a)},"
                    f"picked_cli={picked8a.get('cli') if picked8a else ''},"
                    f"picked_turns={len(picked_turns)},subagents={subagent_leaks},"
                    f"scans=[{scans_8a_txt}])"
                )
            elif disc8a.status == "complete" and disc8a_primary.status == "complete":
                host_8a_summary = f"host_discovery=SKIPPED(scans=[{scans_8a_txt}])"
            else:
                if disc8a is not disc8a_primary and disc8a.status != "complete":
                    c8_issues.append(f"8a_fallback_empty_non_complete(status={disc8a.status})")
                host_8a_summary = f"host_discovery=FAIL(scans=[{scans_8a_txt}])"

            # 8b. Isolated 0-turn cold-start live daemon E2E (mini Git repo + isolated HOME; zero host write)
            cs_repo = Path(td) / "cold-start-mini-repo"
            (cs_repo / "src").mkdir(parents=True, exist_ok=True)
            (cs_repo / ".agents" / "skills" / "demo-skill").mkdir(parents=True, exist_ok=True)
            (cs_repo / "src" / "cold_router.py").write_text(
                "def route_cold_start(cwd: str) -> str:\n    return cwd\n",
                encoding="utf-8",
            )
            (cs_repo / ".agents" / "skills" / "demo-skill" / "SKILL.md").write_text(
                "---\nname: demo-skill\ndescription: Isolated E2E cold-start verification skill.\n---\n\n# Demo Skill\n",
                encoding="utf-8",
            )
            iso_git_home = Path(td) / "iso_git_home"
            iso_git_home.mkdir(parents=True, exist_ok=True)
            git_env_8b = {
                **sanitized_git_read_env,
                "HOME": str(iso_git_home),
                "XDG_CONFIG_HOME": str(iso_git_home / ".config"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "avi-e2e",
                "GIT_AUTHOR_EMAIL": "avi-e2e@invalid.local",
                "GIT_COMMITTER_NAME": "avi-e2e",
                "GIT_COMMITTER_EMAIL": "avi-e2e@invalid.local",
            }
            for g_cmd in (
                ["git", "-c", "init.templateDir=", "-c", "core.hooksPath=/dev/null", "init", "-q"],
                ["git", "-c", "core.hooksPath=/dev/null", "add", "-A"],
                [
                    "git",
                    "-c",
                    "commit.gpgsign=false",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "commit",
                    "-q",
                    "-m",
                    "init cold-start mini repo",
                ],
            ):
                gp = subprocess.run(
                    g_cmd,
                    cwd=str(cs_repo),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=git_env_8b,
                    timeout=5.0,
                    check=False,
                )
                if gp.returncode != 0:
                    c8_issues.append(f"8b_git_failed({' '.join(g_cmd)})")
                    break

            iso_cs_home = Path(td) / "iso_cs_home"
            hist_day_dir = iso_cs_home / ".codex" / "sessions" / "2026" / "05" / "01"
            new_day_dir = iso_cs_home / ".codex" / "sessions" / "2026" / "05" / "02"
            hist_day_dir.mkdir(parents=True, exist_ok=True)
            new_day_dir.mkdir(parents=True, exist_ok=True)

            cs_hist_sid = "33333333-4444-4555-8666-777777777777"
            cs_hist_rollout = hist_day_dir / f"rollout-2026-05-01T10-00-00-{cs_hist_sid}.jsonl"
            cs_hist_rollout.write_text(
                json.dumps(
                    {"type": "session_meta", "payload": {"id": cs_hist_sid, "source": "cli", "cwd": str(cs_repo)}}
                )
                + "\n",
                encoding="utf-8",
            )
            for t_idx in range(1, 5):
                _append_codex_turn(
                    cs_hist_rollout,
                    t_idx,
                    f"第 {t_idx} 轮请检查 src/cold_router.py 与 demo-skill 的冷启动上下文拼接策略，避免误把空会话当冷猜测。",
                    f"第 {t_idx} 轮已核实 src/cold_router.py 与 .agents/skills/demo-skill/SKILL.md，确认冷启动回退保留历史上下文与项目索引。\n"
                    + ("# cold-start historical context verification detail line\n" * 6),
                )

            cs_new_sid = "44444444-5555-4666-8777-888888888888"
            cs_new_rollout = new_day_dir / f"rollout-2026-05-02T10-00-00-{cs_new_sid}.jsonl"
            cs_new_rollout.write_text(
                json.dumps(
                    {"type": "session_meta", "payload": {"id": cs_new_sid, "source": "cli", "cwd": str(cs_repo)}}
                )
                + "\n",
                encoding="utf-8",
            )
            write_session_registry_entry(
                rt_dir,
                cli="codex",
                session_id=cs_new_sid,
                jsonl_path=str(cs_new_rollout),
                cwd=str(cs_repo),
                tmux_pane=pane_id,
                tmux_socket=tmux_sock_path,
                tty=pane_tty,
            )

            cs_tracker: SessionTracker | None = None
            orig_daemon_tracker = daemon.tracker
            orig_daemon_cfg = daemon.cfg
            orig_refiner_cfg = getattr(refiner, "cfg", None)
            orig_asr_cfg = getattr(asr_proxy._inner, "cfg", None)
            cs_s1_ok = False
            cs_prior_blk_ok = False
            cs_ctx_chars = 0
            cs_ctx_fallback = ""
            cs_tmux_ok = False
            cs_captured_ref_reqs: list[tuple[list[str], str]] = []
            cs_capture_lock = threading.Lock()
            try:
                with _intercept_c8b_refiner_request_blocks(cs_captured_ref_reqs, cs_capture_lock):
                    cs_tracker = SessionTracker(
                        home_dir=iso_cs_home,
                        env={**e2e_env, "HOME": str(iso_cs_home)},
                        runtime_dir=rt_dir,
                        proc_root=rt_dir / "no_proc",
                        tmux_socket=tmux_sock_path,
                        cold_start_fallback="auto",
                    )
                    daemon.tracker = cs_tracker
                    daemon.cfg = dataclasses.replace(
                        orig_daemon_cfg,
                        refiner=_replace_refiner_cfg(orig_daemon_cfg.refiner, cold_start_fallback="auto"),
                    )
                    if orig_refiner_cfg is not None:
                        refiner.cfg = dataclasses.replace(
                            orig_refiner_cfg,
                            refiner=_replace_refiner_cfg(orig_refiner_cfg.refiner, cold_start_fallback="auto"),
                        )
                    if orig_asr_cfg is not None:
                        asr_proxy._inner.cfg = dataclasses.replace(
                            orig_asr_cfg,
                            refiner=_replace_refiner_cfg(orig_asr_cfg.refiner, cold_start_fallback="auto"),
                        )

                    subprocess.run(
                        [tmux_bin, "-L", sock_name, "select-pane", "-t", pane_id, "-T", f"codex · cold-start-mini-repo [#{cs_new_sid[:8]}]"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        env=tmux_clean_env,
                        timeout=2.0,
                        check=False,
                    )
                    platform.set_foreground_window(
                        ForegroundWindow(
                            hwnd=7171,
                            process="WindowsTerminal",
                            title=f"codex · cold-start-mini-repo [codex:#{cs_new_sid[:8]}]",
                            tty="",
                            cwd=str(cs_repo),
                        )
                    )
                    c8b_marker = f"__AVI_C8B_SEP_{os.getpid()}_{uuid.uuid4().hex[:8]}__"
                    subprocess.run(
                        [tmux_bin, "-L", sock_name, "send-keys", "-t", pane_id, "-l", c8b_marker],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        env=tmux_clean_env,
                        timeout=2.0,
                        check=True,
                    )
                    subprocess.run(
                        [tmux_bin, "-L", sock_name, "send-keys", "-t", pane_id, "Enter"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        env=tmux_clean_env,
                        timeout=2.0,
                        check=True,
                    )
                    time.sleep(0.05)

                    cs_wav = Path(utterance_items[0]["wav_path"]).read_bytes()
                    _cs_seq, rec_cs, asr_cs, fin_cs = _run_daemon_probe_utterance(cs_wav)
                for priv_s in (asr_cs, fin_cs):
                    if len(priv_s) >= 6:
                        private_replay_prose.append(priv_s)
                if cs_policy := _detect_record_policy_block(rec_cs):
                    c8_issues.append(f"8b_policy_blocked({cs_policy})")
                    _trip_policy_abort("C8_cold_start_real_discovery", "C8b", cs_policy)

                cs_ctx_chars = int(rec_cs.get("ctx_chars") or 0)
                cs_ctx_fallback = str(rec_cs.get("ctx_fallback") or "")
                cs_ref_fb = str(rec_cs.get("refiner_fallback") or "")
                fb_issue = _check_c8b_refiner_fallback(
                    cs_ref_fb, expects_stage2=expects_stage2, single_hop=asr_proxy.single_hop
                )
                if fb_issue:
                    c8_issues.append(fb_issue)

                if expects_stage2:
                    with cs_capture_lock:
                        req_snap = list(cs_captured_ref_reqs)
                    if not req_snap:
                        c8_issues.append("8b_no_live_refiner_request")
                    else:
                        req_blks, req_final = req_snap[-1]
                        cs_s1_ok = ("demo-skill" in req_final) and ("src/cold_router.py" in req_final)
                        cs_prior_blk_ok = any(b.startswith("<prior_session_reference") for b in req_blks)
                elif asr_proxy.single_hop:
                    last_asr_ctx = asr_proxy.last_context
                    sh_blks = tuple(getattr(last_asr_ctx, "context_blocks", ()) or ())
                    sh_git = str(getattr(last_asr_ctx, "git_block", "") or "")
                    cs_s1_ok = ("demo-skill" in sh_git) and ("src/cold_router.py" in sh_git)
                    cs_prior_blk_ok = any(b.startswith("<prior_session_reference") for b in sh_blks)
                else:
                    last_asr_ctx = asr_proxy.last_context
                    hw_all = " ".join(
                        tuple(getattr(last_asr_ctx, "hotwords", ()) or ())
                        + tuple(getattr(last_asr_ctx, "dynamic_hotwords", ()) or ())
                    )
                    cs_s1_ok = ("demo-skill" in hw_all) or ("cold_router" in hw_all)
                    cs_prior_blk_ok = True

                if not cs_s1_ok:
                    c8_issues.append("8b_s1_skill_or_path_missing_in_live_request")
                if (expects_stage2 or asr_proxy.single_hop) and not cs_prior_blk_ok:
                    c8_issues.append("8b_prior_block_missing_in_live_request")
                if not rec_cs.get("ok") or not rec_cs.get("pasted"):
                    c8_issues.append("8b_failed_or_unpasted")
                if expects_stage2 or asr_proxy.single_hop:
                    if cs_ctx_fallback != "prior_session":
                        c8_issues.append(f"8b_ctx_fallback({cs_ctx_fallback!r}!='prior_session')")
                    if cs_ctx_chars <= 0:
                        c8_issues.append(f"8b_ctx_chars({cs_ctx_chars}<=0)")
                elif cs_ctx_fallback not in ("prior_session", "prior_hotwords"):
                    c8_issues.append(f"8b_ctx_fallback({cs_ctx_fallback!r})")

                time.sleep(0.06)
                cap_cs = subprocess.run(
                    [tmux_bin, "-L", sock_name, "capture-pane", "-p", "-J", "-S", "-", "-t", pane_id],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=tmux_clean_env,
                    timeout=3.0,
                    check=True,
                )
                m_pos = cap_cs.stdout.rfind(c8b_marker)
                if m_pos < 0:
                    cs_tmux_ok = False
                    c8_issues.append("8b_tmux_marker_missing")
                else:
                    cs_pane_after = "\n".join(
                        ln.strip() for ln in cap_cs.stdout[m_pos + len(c8b_marker) :].splitlines() if ln.strip()
                    )
                    cs_tmux_ok = _pane_contains_delivered(fin_cs, cs_pane_after)
                    if not cs_tmux_ok:
                        c8_issues.append("8b_missing_in_tmux_after_marker")
            finally:
                daemon.tracker = orig_daemon_tracker
                daemon.cfg = orig_daemon_cfg
                if orig_refiner_cfg is not None:
                    refiner.cfg = orig_refiner_cfg
                if orig_asr_cfg is not None:
                    asr_proxy._inner.cfg = orig_asr_cfg
                if cs_tracker is not None:
                    cs_tracker.close()
                platform.set_foreground_window(orig_fg_win)
                subprocess.run(
                    [tmux_bin, "-L", sock_name, "select-pane", "-t", pane_id, "-T", f"codex · avi [#{sid[:8]}]"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=tmux_clean_env,
                    timeout=2.0,
                    check=False,
                )

            c8_ms = max(0, int(round((time.monotonic() - t_c8_0) * 1000)))
            checks.append(
                {
                    "id": "C8_cold_start_real_discovery",
                    "ok": not c8_issues and not policy_abort["tripped"],
                    "elapsed_ms": c8_ms,
                    "detail": (
                        f"{host_8a_summary}, "
                        f"iso_0turn_e2e=(s1={cs_s1_ok},prior_blk={cs_prior_blk_ok},"
                        f"ctx_fallback={cs_ctx_fallback},ctx_chars={cs_ctx_chars},tmux={cs_tmux_ok})"
                        + (f", issues={'; '.join(c8_issues)}" if c8_issues else "")
                    ),
                }
            )
            if policy_abort["tripped"]:
                raise _PolicyAbortStop()

            # Subcheck 4 (run before final diag audit so diag.jsonl + diagnose_live cover both normal & fault records)
            expected_total_records = expected_ok_records
            if not args.skip_fault_check:
                t_flt0 = time.monotonic()
                fault_seq = expected_ok_records + 1
                expected_total_records = fault_seq
                platform.enqueue_wav(Path(utterance_items[0]["wav_path"]).read_bytes())
                asr_proxy.fail_error_msg = f"simulated_upstream_failure Bearer {canary_secret}"
                time.sleep(debounce_wait)
                f_start = send_control_command(rt_dir, {"cmd": "rec_start", "silent_hud": True})
                time.sleep(0.04)
                f_stop = send_control_command(rt_dir, {"cmd": "rec_stop", "silent_hud": True})
                st_after_4 = _wait_daemon_idle(rt_dir, expected_results=fault_seq)
                asr_proxy.fail_error_msg = ""

                failed_wavs = list_failed_audios(rt_dir)
                failed_mode_ok = bool(
                    failed_wavs
                    and all((os.lstat(p).st_mode & 0o777) == 0o600 for p in failed_wavs)
                )
                rec4 = next(
                    (r for r in (st_after_4.get("recent_results") or []) if int(r.get("seq_id") or 0) == fault_seq),
                    {},
                )
                err_txt = str(rec4.get("error") or "")
                redacted_ok = (canary_secret not in err_txt) and ("[REDACTED]" in err_txt)

                # Also verify diagnose_live.py --json against this live isolated runtime_dir
                diag_proc = subprocess.run(
                    [
                        sys.executable,
                        str(_REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "diagnose_live.py"),
                        "--runtime-dir",
                        str(rt_dir),
                        "--json",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=e2e_env,
                    timeout=10.0,
                    check=False,
                )
                diag_raw = diag_proc.stdout or ""
                diag_obj = json.loads(diag_raw) if diag_proc.returncode == 0 and diag_raw.strip() else {}
                diag_recs = diag_obj.get("recent_results") or []
                diag_rec4 = next((r for r in diag_recs if int(r.get("seq_id") or 0) == fault_seq), {})
                diag_clean = (
                    diag_proc.returncode == 0
                    and canary_secret not in diag_raw
                    and str(rt_dir) not in diag_raw
                    and "saved_audio" not in diag_rec4
                    and diag_rec4.get("has_saved_audio") is True
                )
                flt_ok = bool(
                    f_start.get("ok")
                    and f_stop.get("ok")
                    and rec4.get("ok") is False
                    and failed_mode_ok
                    and redacted_ok
                    and diag_clean
                )
                flt_ms = max(0, int(round((time.monotonic() - t_flt0) * 1000)))
                checks.append(
                    {
                        "id": "C4_fault_recovery_redaction",
                        "ok": flt_ok,
                        "elapsed_ms": flt_ms,
                        "detail": (
                            f"failed_wav_0600={failed_mode_ok}(count={len(failed_wavs)}), "
                            f"secret_redacted={redacted_ok}, diagnose_json_clean={diag_clean}"
                        ),
                    }
                )

            # Subcheck 3: CLI `status --history` & `diag.jsonl` (0600, complete metrics, zero spoken prose)
            t_tel0 = time.monotonic()
            tel_path = rt_dir / DIAG_FILENAME
            tel_st = os.lstat(tel_path) if tel_path.exists() else None
            tel_mode_0600 = bool(
                tel_st is not None
                and stat.S_ISREG(tel_st.st_mode)
                and (tel_st.st_mode & 0o777) == 0o600
            )
            tel_raw_text = tel_path.read_text(encoding="utf-8") if tel_mode_0600 else ""
            disk_records = read_diag_history(rt_dir, limit=50)

            st_cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(_REPO_ROOT / "bin" / "agent-voice-input"),
                    "status",
                    "--history",
                    "50",
                    "--json",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=e2e_env,
                timeout=8.0,
                check=False,
            )
            st_cli_raw = st_cli_proc.stdout or ""
            st_cli_obj = json.loads(st_cli_raw) if st_cli_proc.returncode == 0 and st_cli_raw.strip() else {}
            cli_recs = st_cli_obj.get("recent_results") or []

            required_latency_keys = (
                "gate_ms",
                "sync_ms",
                "asr_ms",
                "refine_init_ms",
                "refine_ms",
                "deliver_ms",
                "total_ms",
            )
            ok_recs = [r for r in disk_records if r.get("ok") is True]
            lat_keys_present = len(ok_recs) == expected_ok_records and all(
                all(k in r for k in required_latency_keys) for r in ok_recs
            )

            # Verify zero spoken prose & zero secrets in diag.jsonl and `status --history`
            forbidden_prose: list[str] = list(private_replay_prose)
            for item in (*utterance_items, non_git_item):
                forbidden_prose.extend(item.get("probe_phrases", ()))
            if not used_custom_wav:
                for u_rep in utterance_reports:
                    for full_s in (u_rep["asr_text"], u_rep["refined_text"]):
                        if len(full_s) >= 6:
                            forbidden_prose.append(full_s)

            combined_audit_blob = tel_raw_text + "\n" + st_cli_raw
            prose_leaked = any(p and p in combined_audit_blob for p in forbidden_prose)
            secret_leaked = any(sec in combined_audit_blob for sec in all_secrets)
            counts_match = (len(disk_records) == expected_total_records) and (len(cli_recs) == expected_total_records)
            tel_ok = bool(
                tel_mode_0600
                and st_cli_proc.returncode == 0
                and counts_match
                and lat_keys_present
                and not prose_leaked
                and not secret_leaked
            )
            tel_ms = max(0, int(round((time.monotonic() - t_tel0) * 1000)))
            checks.append(
                {
                    "id": "C3_diag_privacy_contract",
                    "ok": tel_ok,
                    "elapsed_ms": tel_ms,
                    "detail": (
                        f"mode_0600={tel_mode_0600}, records={len(disk_records)}/{expected_total_records}, "
                        f"latency_fields={lat_keys_present}, zero_prose={not prose_leaked}, zero_secrets={not secret_leaked}"
                    ),
                }
            )

            # Subcheck 7: Pure offscreen native HUD & shim geometry self-check (zero clipboard / desktop disruption)
            t_hud_sc0 = time.monotonic()

            def _validate_hud_self_check(
                ok_flag: bool, payload: Mapping[str, Any], err_msg: str, label: str
            ) -> tuple[bool, str]:
                if not ok_flag:
                    return False, f"{label} failed: {err_msg}"
                if payload.get("ok") is not True or payload.get("mode") != "self-check":
                    return (
                        False,
                        f"{label} unexpected payload: ok={payload.get('ok')!r}, mode={payload.get('mode')!r}",
                    )
                raw_cases = payload.get("hud_layout_cases")
                if isinstance(raw_cases, bool) or not isinstance(raw_cases, int) or raw_cases <= 0:
                    return False, f"{label} missing/invalid hud_layout_cases={raw_cases!r}"
                extra = f", cache_hit={payload.get('cache_hit')}" if "cache_hit" in payload else ""
                return True, f"{label} ok=True, hud_layout_cases={raw_cases}{extra}"

            if sys.platform == "darwin":
                shim_bin, shim_err = platform_macos.compile_mac_shim(
                    env=e2e_env, cache_dir=iso_cache_dir, cfg=cfg
                )
                if shim_bin is not None:
                    sc_ok_raw, sc_json, sc_err = platform_macos.run_mac_shim_self_check(
                        shim_bin, e2e_env, cfg=cfg, timeout=15.0
                    )
                    sc_ok, hud_sc_detail = _validate_hud_self_check(
                        sc_ok_raw, sc_json, sc_err, "mac_shim --self-check"
                    )
                else:
                    sc_ok = False
                    hud_sc_detail = f"mac_shim compile failed: {shim_err}"
            elif platform_wsl.is_wsl(clean_env):
                if not os.path.isfile(platform_wsl.POWERSHELL_EXE):
                    sc_ok = False
                    hud_sc_detail = (
                        f"WSL detected but PowerShell not found at {platform_wsl.POWERSHELL_EXE}"
                    )
                else:
                    win_cache_dir = iso_cache_dir / "win_shim_cache"
                    win_cache_dir.mkdir(parents=True, exist_ok=True)
                    sc_ok_raw, sc_json, sc_err = platform_wsl.run_win_shim_self_check(
                        "self-check", env=clean_env, cache_dir=win_cache_dir, timeout=60.0
                    )
                    sc_ok, hud_sc_detail = _validate_hud_self_check(
                        sc_ok_raw, sc_json, sc_err, "win_shim -Mode self-check"
                    )
            else:
                sc_ok = True
                hud_sc_detail = "skipped (no native Windows/macOS shim on pure Linux)"
            hud_sc_ms = max(0, int(round((time.monotonic() - t_hud_sc0) * 1000)))
            checks.append(
                {
                    "id": "C7_native_hud_self_check",
                    "ok": sc_ok,
                    "elapsed_ms": hud_sc_ms,
                    "detail": hud_sc_detail,
                }
            )
        except _PolicyAbortStop:
            pass
        finally:
            if daemon is not None:
                try:
                    send_control_command(rt_dir, {"cmd": "shutdown"}, timeout_sec=1.5)
                except Exception:
                    pass
                daemon.close()
            else:
                for res_obj in (refiner, asr_proxy, tracker):
                    close_fn = getattr(res_obj, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass
            if daemon_thr is not None and daemon_thr.is_alive():
                daemon_thr.join(timeout=4.0)
            if tmux_started:
                subprocess.run(
                    [tmux_bin, "-L", sock_name, "kill-server"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=tmux_clean_env,
                    timeout=3.0,
                    check=False,
                )
            if tmux_sock_path:
                try:
                    Path(tmux_sock_path).unlink(missing_ok=True)
                except OSError:
                    pass

    # Keep checks ordered C1, C2, C3, C4
    checks.sort(key=lambda c: c["id"])
    suite_ok = all(c["ok"] for c in checks) and not policy_abort["tripped"]
    suite_ms = max(0, int(round((time.monotonic() - t_suite0) * 1000)))

    summary_payload = {
        "ok": suite_ok,
        "version": __version__,
        "elapsed_ms": suite_ms,
        "policy_circuit_breaker": dict(policy_abort),
        "host_daemon": host_daemon_info,
        "host_saved_replay_status": host_replay_status,
        "checks": checks,
        "utterances": utterance_reports,
        "saved_replays": saved_replay_reports,
    }

    if args.json:
        rendered = json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n"
    else:
        ts_str = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime())
        md_lines = [
            f"# `agent-voice-input` End-to-End Live System Report (`v{__version__}`)",
            "",
            f"- Result: **`{'ABORTED(POLICY_CIRCUIT_BREAKER)' if policy_abort['tripped'] else ('PASS' if suite_ok else 'FAIL')}`** (`{sum(1 for c in checks if c['ok'])}/{len(checks)}` checks passed in `{suite_ms}ms`)",
            f"- Timestamp: `{ts_str}` | Isolation: `<temp>/avi-e2e-*` + `tmux -L {sock_name}` (cleaned)",
            "",
        ]
        if policy_abort["tripped"]:
            md_lines.extend(
                [
                    f"> **POLICY CIRCUIT BREAKER TRIPPED**: check=`{policy_abort['check']}`, "
                    f"sample=`{redact_fn(policy_abort['sample_id'])}`, "
                    f"reason=`{redact_fn(policy_abort['reason'])}` — remaining live checks aborted",
                    "",
                ]
            )
        md_lines.extend(
            [
                "## System Check Summary",
                "",
                "| Check | Status | Elapsed (ms) | Verification Detail |",
                "| :--- | :--- | ---: | :--- |",
            ]
        )
        for c in checks:
            md_lines.append(
                f"| `{c['id']}` | `{'PASS' if c['ok'] else 'FAIL'}` | {c['elapsed_ms']} | {redact_fn(c['detail'])} |"
            )
        md_lines.extend(
            [
                "",
                "## Serial Utterance Latencies & Prefix Cache",
                "",
                "| ID | Audio(s) | Sync | ASR | Init | Refine | Deliv | Total(ms) | Ctx(ch/chr) | In / Cached (Hit%) | Status |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
            ]
        )
        for u in utterance_reports:
            in_t = u["input_tokens"]
            c_t = u["cached_input_tokens"]
            tok_str = (
                f"{in_t} / {c_t} ({u['cache_hit_pct']:.1f}%)"
                if (isinstance(in_t, int) and isinstance(c_t, int) and u["cache_hit_pct"] is not None)
                else (f"{in_t} / -" if isinstance(in_t, int) else "-")
            )
            st_label = "PASS" if u["ok"] else f"FAIL({','.join(u['issues'])})"
            md_lines.append(
                f"| {u['id']} (`{u['name']}`) | {u['audio_sec']:.2f} | {u['sync_ms']} | {u['asr_ms']} | "
                f"{u['refine_init_ms']} | {u['refine_ms']} | {u['deliver_ms']} | {u['total_ms']} | "
                f"{u['ctx_chunks']}/{u['ctx_chars']} | {tok_str} | {st_label} |"
            )
        md_lines.extend(
            [
                "",
                "## Stage 1 ASR -> Stage 2 Refiner -> Isolated `tmux` Readback",
                "",
                "| ID | ASR Draft | Refined Output | `tmux capture-pane` Readback |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )
        for u in utterance_reports:
            md_lines.append(
                f"| {u['id']} | {_fmt_cell(u['asr_text'])} | {_fmt_cell(u['refined_text'])} | {_fmt_cell(u['tmux_line'])} |"
            )
        md_lines.extend(
            [
                "",
                f"## MP3 Archive & Saved Recording Replay (`{host_replay_status}` — Privacy-Safe Metrics Only)",
                "",
                "| ID | Source | Audio(s) | ASR | Refine | Deliv | Total(ms) | In / Cached (Hit%) | Chars (ASR->Final) | `tmux` Verified | Status |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- | :--- | :--- |",
            ]
        )
        for sr in saved_replay_reports:
            in_t = sr["input_tokens"]
            c_t = sr["cached_input_tokens"]
            tok_str = (
                f"{in_t} / {c_t} ({sr['cache_hit_pct']:.1f}%)"
                if (isinstance(in_t, int) and isinstance(c_t, int) and sr["cache_hit_pct"] is not None)
                else (f"{in_t} / -" if isinstance(in_t, int) else "-")
            )
            st_lbl = "PASS" if sr["ok"] else f"FAIL({','.join(sr['issues'])})"
            md_lines.append(
                f"| {sr['id']} | `{sr['source']}` | {sr['audio_sec']:.2f} | {sr['asr_ms']} | "
                f"{sr['refine_ms']} | {sr['deliver_ms']} | {sr['total_ms']} | {tok_str} | "
                f"{sr['asr_chars']} -> {sr['final_chars']} | `{sr['tmux_verified']}` | {st_lbl} |"
            )
        rendered = "\n".join(md_lines) + "\n"

    if args.out:
        out_p = Path(args.out).expanduser().resolve()
        _atomic_write_0600(out_p, rendered.encode("utf-8"))
    print(rendered, end="")
    if policy_abort["tripped"]:
        return 3
    return 0 if suite_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
