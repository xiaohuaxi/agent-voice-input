"""Offline Stage 1 unit tests for ``codex-cli`` native audio single-hop (v0.29.0)."""
from __future__ import annotations

import array
import base64
import io
import json
import math
import os
from pathlib import Path
import struct
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock
import wave

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input.asr_base import (  # noqa: E402
    AsrError,
    BaseAsrProvider,
    _coerce_context,
    _prepare_single_hop_audio,
)
from agent_voice_input.asr_providers import (  # noqa: E402
    CODEX_CLI_ASR_MAX_CHUNK_SEC,
    CodexCliAudioProvider,
    create_asr_provider,
    transcribe,
)
from agent_voice_input.audio_proc import (  # noqa: E402
    AudioError,
    SINGLE_HOP_MP3_MIN_WAV_BYTES,
    encode_wav_to_mp3_bytes,
)
from agent_voice_input.cancel import CancelToken  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    CODEX_CLI_AUDIO_QUOTA_ESTIMATE,
    DEFAULT_ASR_EFFORTS,
    DEFAULT_ASR_MODELS,
    VALID_ASR_PROVIDERS,
    AsrConfig,
    Config,
    ConfigError,
    GeneralHistoryConfig,
    RefinerConfig,
    _validate_config,
    build_codex_cli_audio_quota_estimate,
    explain_pipeline_selection,
    load_config,
    redact_secrets,
    resolve_asr_api,
    resolve_credentials,
)
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.prompts import (  # noqa: E402
    CODEX_NO_TOOLS_NOTE,
    GPT_ANTI_COMPRESSION_ADDENDUM,
    INLINE_HOTWORDS_SYSTEM_ADDENDUM,
    SINGLE_HOP_GENERAL_PERSONAL_HISTORY_GUIDANCE,
    SINGLE_HOP_MULTI_TURN_TASK_REMINDER,
    build_single_hop_audio_system_prompt,
)
from agent_voice_input.refiner_codex_cli import (  # noqa: E402
    CODEX_AUDIO_PREFERRED_MODELS,
    CodexCliRefiner,
    CodexRuntimeStatus,
    _CodexModelInfo,
    _codex_error_from_rpc_error,
    _codex_parse_model_catalog,
    _codex_select_model_and_effort,
    select_audio_model_from_catalog,
)
from agent_voice_input.refiner_core import NoopRefiner  # noqa: E402
from tests._win_test_helpers import write_fake_python_cli  # noqa: E402


def _make_wav_bytes(duration_sec: float = 0.2, sample_rate: int = 16000) -> bytes:
    n_samples = max(160, int(round(duration_sec * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 1200) * n_samples)
    return buf.getvalue()


FAKE_AUDIO_CODEX_SCRIPT = textwrap.dedent(
    """\
    import json
    import os
    import sys
    import time

    CFG_PATH = {cfg_path!r}
    LOG_PATH = {log_path!r}
    STATE_PATH = {state_path!r}

    def _load_cfg():
        with open(CFG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def _log(entry):
        payload = (json.dumps(entry, ensure_ascii=False) + "\\n").encode("utf-8")
        with open(LOG_PATH, "ab") as fh:
            fh.write(payload)
            fh.flush()

    def _load_state():
        if os.path.exists(STATE_PATH):
            with open(STATE_PATH, "r", encoding="utf-8") as fh:
                return json.load(fh)
        return {{"spawns": 0, "threads": 0, "turns": 0}}

    def _save_state(st):
        with open(STATE_PATH, "w", encoding="utf-8") as fh:
            json.dump(st, fh)

    def _send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    cfg = _load_cfg()
    if sys.argv[1:3] == ["login", "status"]:
        sys.stdout.write(cfg.get("login_status_stdout", "Logged in using ChatGPT\\n"))
        sys.stdout.flush()
        sys.exit(int(cfg.get("login_status_rc", 0)))
    st = _load_state()
    st["spawns"] = st.get("spawns", 0) + 1
    _save_state(st)
    _log({{"event": "spawn", "spawn_idx": st["spawns"], "argv": sys.argv[1:]}})
    pending_interrupt = None

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {{}}

        if method == "initialize":
            _send({{"jsonrpc": "2.0", "id": req_id, "result": {{"serverInfo": {{"name": "fake-codex"}}}}}})
            continue
        if method == "initialized":
            continue
        if method == "account/read":
            acct = cfg.get("account", {{"type": "chatgpt", "planType": "ProLite"}})
            _send({{"jsonrpc": "2.0", "id": req_id, "result": {{"account": acct, "userId": cfg.get("user_id", "u1")}}}})
            continue
        if method == "config/read":
            _send({{"jsonrpc": "2.0", "id": req_id, "result": {{"config": {{"model_provider": "openai"}}, "layers": []}}}})
            continue
        if method == "model/list":
            models = cfg.get(
                "models",
                [
                    {{
                        "id": "gpt-6.3-astra",
                        "model": "gpt-6.3-astra",
                        "inputModalities": ["text", "image", "audio"],
                        "isDefault": True,
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": ["low", "medium", "high"],
                    }},
                    {{
                        "id": "gpt-6.1-terra",
                        "model": "gpt-6.1-terra",
                        "inputModalities": ["text", "image"],
                        "isDefault": False,
                        "defaultReasoningEffort": "low",
                        "supportedReasoningEfforts": ["low", "medium"],
                    }},
                ],
            )
            _send({{"jsonrpc": "2.0", "id": req_id, "result": {{"data": models}}}})
            continue
        if method == "thread/start":
            st = _load_state()
            st["threads"] = st.get("threads", 0) + 1
            tid = f"thr-{{st['threads']}}"
            _save_state(st)
            _log({{"event": "thread/start", "thread_id": tid, "params": params}})
            _send(
                {{
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {{
                        "thread": {{"id": tid}},
                        "model": params.get("model", "gpt-6.3-astra"),
                        "modelProvider": "openai",
                    }},
                }}
            )
            continue
        if method == "thread/unsubscribe":
            cfg = _load_cfg()
            _log({{"event": "thread/unsubscribe", "threadId": params.get("threadId")}})
            if cfg.get("unsubscribe_hang"):
                continue
            unsub_err = cfg.get("unsubscribe_error")
            if unsub_err:
                _send({{"jsonrpc": "2.0", "id": req_id, "error": unsub_err}})
                continue
            _send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
            continue
        if method == "turn/start":
            cfg = _load_cfg()
            st = _load_state()
            st["turns"] = st.get("turns", 0) + 1
            turn_idx = st["turns"]
            _save_state(st)
            tid = params.get("threadId", "")
            turn_id = f"turn-{{turn_idx}}"
            log_params = params
            if cfg.get("compact_log"):
                compact_inputs = []
                for item in params.get("input") or []:
                    if isinstance(item, dict) and item.get("type") == "audio":
                        u = str(item.get("url") or "")
                        compact_inputs.append({{"type": "audio", "url_prefix": u[:32], "url_len": len(u)}})
                    else:
                        compact_inputs.append(item)
                log_params = {{**params, "input": compact_inputs}}
            _log({{"event": "turn/start", "turn_idx": turn_idx, "threadId": tid, "params": log_params}})

            if cfg.get("emit_tool_before_turn_start_response") == turn_idx:
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "item/started",
                        "params": {{"threadId": tid, "turnId": turn_id, "item": {{"type": "commandExecution"}}}},
                    }}
                )
                after_mode = cfg.get("after_pre_response_tool", "rpc_error")
                if after_mode == "missing_turn_id":
                    _send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
                else:
                    _send(
                        {{
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {{"code": -32000, "message": "temporary 503 after tool"}},
                        }}
                    )
                continue

            sync_errs = cfg.get("turn_start_rpc_errors") or []
            if turn_idx <= len(sync_errs) and sync_errs[turn_idx - 1]:
                _send({{"jsonrpc": "2.0", "id": req_id, "error": sync_errs[turn_idx - 1]}})
                continue

            _send({{"jsonrpc": "2.0", "id": req_id, "result": {{"turn": {{"id": turn_id}}}}}})

            async_errs = cfg.get("async_turn_failed_errors") or []
            if turn_idx <= len(async_errs) and async_errs[turn_idx - 1]:
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {{
                            "threadId": tid,
                            "turn": {{
                                "id": turn_id,
                                "status": "failed",
                                "error": async_errs[turn_idx - 1],
                            }},
                        }},
                    }}
                )
                continue

            if cfg.get("emit_tool_on_turn") == turn_idx:
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "item/started",
                        "params": {{"threadId": tid, "turnId": turn_id, "item": {{"type": "commandExecution"}}}},
                    }}
                )
                continue

            if cfg.get("fail_turn_once") and turn_idx == 1:
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {{
                            "threadId": tid,
                            "turn": {{
                                "id": turn_id,
                                "status": "failed",
                                "error": {{"codexErrorInfo": "server_error", "message": "temporary 503"}},
                            }},
                        }},
                    }}
                )
                continue

            replies = cfg.get("replies") or ["你好，世界。"]
            reply = replies[min(turn_idx - 1, len(replies) - 1)]
            cached = 120 if turn_idx > 1 else 0
            _send(
                {{
                    "jsonrpc": "2.0",
                    "method": "thread/tokenUsage/updated",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "tokenUsage": {{
                            "last": {{
                                "inputTokens": 400,
                                "cachedInputTokens": cached,
                                "outputTokens": 24,
                                "reasoningOutputTokens": 0,
                            }}
                        }},
                    }},
                }}
            )
            commentaries = cfg.get("commentary_replies") or []
            if turn_idx <= len(commentaries) and commentaries[turn_idx - 1]:
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {{
                            "threadId": tid,
                            "turnId": turn_id,
                            "item": {{
                                "type": "agentMessage",
                                "phase": "commentary",
                                "text": commentaries[turn_idx - 1],
                            }},
                        }},
                    }}
                )
            if cfg.get("wait_for_interrupt_on_turn") == turn_idx:
                pending_interrupt = (tid, turn_id)
                _log({{"event": "commentary_sent", "turn_idx": turn_idx, "threadId": tid, "turnId": turn_id}})
                continue
            if cfg.get("emit_interrupted_on_turn") == turn_idx:
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "interrupted"}}}},
                    }}
                )
                continue
            gate_file = cfg.get("turn_gate_file")
            if gate_file and cfg.get("turn_gate_file_on_turn") == turn_idx:
                _log({{"event": "turn_waiting_gate", "turn_idx": turn_idx, "threadId": tid}})
                deadline_g = time.monotonic() + 5.0
                while not os.path.exists(gate_file) and time.monotonic() < deadline_g:
                    time.sleep(0.01)
            refusals = cfg.get("refusal_replies") or []
            if turn_idx <= len(refusals) and refusals[turn_idx - 1]:
                ref_item = {{"type": "agentMessage", "phase": "refusal"}}
                if isinstance(refusals[turn_idx - 1], str):
                    ref_item["text"] = refusals[turn_idx - 1]
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {{
                            "threadId": tid,
                            "turnId": turn_id,
                            "item": ref_item,
                        }},
                    }}
                )
                if cfg.get("eof_after_refusal_on_turn") == turn_idx:
                    sys.exit(0)
            err_notifs = cfg.get("error_notifications") or []
            if turn_idx <= len(err_notifs) and err_notifs[turn_idx - 1]:
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "error",
                        "params": {{
                            "threadId": tid,
                            "turnId": turn_id,
                            "willRetry": False,
                            "error": err_notifs[turn_idx - 1],
                        }},
                    }}
                )
                time.sleep(2.0)
                continue
            if reply is not None:
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {{
                            "threadId": tid,
                            "turnId": turn_id,
                            "item": {{"type": "agentMessage", "phase": "final_answer", "text": reply}},
                        }},
                    }}
                )
            completed_items = cfg.get("completed_turn_items_by_turn") or {{}}
            turn_done_obj = {{"id": turn_id, "status": "completed"}}
            if str(turn_idx) in completed_items:
                turn_done_obj["items"] = completed_items[str(turn_idx)]
            _send(
                {{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{"threadId": tid, "turn": turn_done_obj}},
                }}
            )
            continue
        if method == "turn/interrupt":
            _log({{"event": "turn/interrupt", "params": params}})
            _send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
            if pending_interrupt is not None:
                p_tid, p_turn = pending_interrupt
                pending_interrupt = None
                _send(
                    {{
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {{"threadId": p_tid, "turn": {{"id": p_turn, "status": "interrupted"}}}},
                    }}
                )
            continue
        _send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
    """
)


def _setup_fake_codex(
    td: Path, cfg_data: dict[str, object]
) -> tuple[Path, Path, dict[str, str], Path]:
    cfg_path = td / "fake_cfg.json"
    log_path = td / "fake_log.jsonl"
    state_path = td / "fake_state.json"
    rt_dir = td / "runtime"
    rt_dir.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    bin_path = write_fake_python_cli(
        td / "bin",
        "codex",
        FAKE_AUDIO_CODEX_SCRIPT.format(
            cfg_path=str(cfg_path),
            log_path=str(log_path),
            state_path=str(state_path),
        ),
    )
    env = {
        "HOME": str(td),
        "PATH": os.environ.get("PATH", ""),
        "CODEX_BIN": str(bin_path),
    }
    return bin_path, log_path, env, rt_dir


def _read_log(log_path: Path) -> list[dict[str, object]]:
    if not log_path.exists():
        return []
    return [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _read_log_polling(log_path: Path) -> list[dict[str, object]]:
    """Read complete newline-terminated JSONL entries while fake codex subprocess is running."""
    from tests._jsonl_poll import read_jsonl_polling

    return read_jsonl_polling(log_path)


class TestCodexCliAudioContracts(unittest.TestCase):
    def test_audio_proc_mp3_bitrate_validation_and_forwarding(self) -> None:
        wav = _make_wav_bytes(0.1)
        for bad in (True, False, 0, 7, 321, "32", 32.5):
            with self.assertRaises(ValueError):
                encode_wav_to_mp3_bytes(wav, bitrate_kbps=bad)  # type: ignore[arg-type]

        captured_cmds: list[list[str]] = []

        def _fake_run(cmd, **_kw):
            captured_cmds.append(list(cmd))
            return mock.Mock(
                aborted=False,
                stdin_ok=True,
                stdout_err=False,
                stdout_eof=True,
                returncode=0,
                stdout_chunks=[b"ID3" + b"\x00" * 32],
            )

        with (
            mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch("agent_voice_input.audio_proc._run_bounded_ffmpeg_pipe", side_effect=_fake_run),
        ):
            out64 = encode_wav_to_mp3_bytes(wav)
            out32 = encode_wav_to_mp3_bytes(wav, bitrate_kbps=32)

        self.assertIsNotNone(out64)
        self.assertIsNotNone(out32)
        self.assertIn("64k", captured_cmds[0])
        self.assertIn("32k", captured_cmds[1])

        large_wav = _make_wav_bytes(3.5)
        self.assertGreaterEqual(len(large_wav), SINGLE_HOP_MP3_MIN_WAV_BYTES)
        with mock.patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", return_value=b"mp3data") as enc:
            data, fmt = _prepare_single_hop_audio(large_wav, bitrate_kbps=32)
            self.assertEqual((data, fmt), (b"mp3data", "mp3"))
            self.assertEqual(enc.call_args.kwargs["bitrate_kbps"], 32)
        with mock.patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", return_value=None):
            data, fmt = _prepare_single_hop_audio(large_wav, bitrate_kbps=32)
            self.assertEqual((data, fmt), (large_wav, "wav"))

    def test_config_codex_cli_asr_validation_quota_and_data_audio_redaction(self) -> None:
        self.assertIn("codex-cli", VALID_ASR_PROVIDERS)
        self.assertEqual(DEFAULT_ASR_MODELS["codex-cli"], "gpt-6.3-astra")
        self.assertEqual(DEFAULT_ASR_EFFORTS["codex-cli"], "low")
        self.assertEqual(resolve_asr_api("codex-cli", "", "auto"), "codex-app-server")
        with self.assertRaises(ConfigError):
            resolve_asr_api("codex-cli", "", "chat-completions")

        ac_default = AsrConfig(provider="codex-cli")
        self.assertFalse(ac_default.has_explicit_model("codex-cli"))
        self.assertEqual(ac_default.effective_model("codex-cli"), "gpt-6.3-astra")
        self.assertEqual(ac_default.effective_effort("codex-cli"), "low")
        ac_explicit = AsrConfig(provider="codex-cli", model="gpt-6.3-astra")
        self.assertTrue(ac_explicit.has_explicit_model("codex-cli"))

        # Valid config including fast=True with refiner.provider="off"
        cfg_ok = Config(
            asr=AsrConfig(provider="codex-cli"),
            refiner=RefinerConfig(provider="off", fast=True),
        )
        _validate_config(cfg_ok)

        # Single-hop reflected in explain_pipeline_selection
        exp = explain_pipeline_selection(cfg_ok, resolve_credentials(cfg_ok, {}), env={})
        self.assertTrue(exp["asr"]["single_hop"])
        self.assertEqual(exp["asr"]["api"], "codex-app-server")

        # Forbidden combinations
        for bad_cfg in (
            Config(asr=AsrConfig(provider="codex-cli", base_url="https://api.openai.com/v1")),
            Config(asr=AsrConfig(provider="codex-cli", api_key_env="MY_KEY")),
            Config(asr=AsrConfig(provider="codex-cli", api="chat-completions")),
            Config(
                asr=AsrConfig(provider="codex-cli"),
                refiner=RefinerConfig(force_on_single_hop=True),
            ),
        ):
            with self.assertRaises(ConfigError):
                _validate_config(bad_cfg)

        # Quota estimate single source of truth
        self.assertEqual(CODEX_CLI_AUDIO_QUOTA_ESTIMATE["weekly_share_pct_by_plan"]["prolite"], 13)
        self.assertEqual(CODEX_CLI_AUDIO_QUOTA_ESTIMATE["weekly_share_pct_by_plan"]["plus"], 60)
        self.assertEqual(
            CODEX_CLI_AUDIO_QUOTA_ESTIMATE["weekly_share_pct_by_daily_minutes"][180],
            {"prolite": 38, "plus": 180},
        )
        q_dict = build_codex_cli_audio_quota_estimate("ProLite")
        self.assertEqual(q_dict["billing"], "chatgpt_subscription")
        self.assertEqual(q_dict["plan_type"], "prolite")
        self.assertTrue(q_dict["estimated"])
        self.assertEqual(q_dict["basis_daily_minutes"], 60)
        self.assertEqual(q_dict["mean_utterance_sec"], 18)
        self.assertEqual(q_dict["recommended_heavy_asr"]["model"], "microsoft/mai-transcribe-2.5")

        # data:audio base64 redaction (header preserved, payload stripped, idempotent)
        raw_err = (
            'RPC failed payload={"url":"data:audio/mp3;base64,SUQzBAAAAAAAI1RTU0UAAAAPAA=='
            '","alt":"data:audio/x-wav;rate=16000;base64,UklGR_abc-123="}'
        )
        red = redact_secrets(raw_err, env={})
        self.assertIn("data:audio/mp3;base64,[REDACTED]", red)
        self.assertIn("data:audio/x-wav;rate=16000;base64,[REDACTED]", red)
        self.assertNotIn("SUQzB", red)
        self.assertNotIn("UklGR", red)
        self.assertEqual(redact_secrets(red, env={}), red)

    def test_prompts_and_noop_passthrough_and_context_coercion(self) -> None:
        p_agent = build_single_hop_audio_system_prompt(
            mode="agent",
            extra_instructions=("Prefer concise technical terms",),
            include_no_tools_note=True,
            include_anti_compression=True,
        )
        self.assertIn(CODEX_NO_TOOLS_NOTE.strip(), p_agent)
        self.assertIn(GPT_ANTI_COMPRESSION_ADDENDUM.strip(), p_agent)
        self.assertIn("Prefer concise technical terms", p_agent)
        self.assertNotIn(INLINE_HOTWORDS_SYSTEM_ADDENDUM.strip(), p_agent)
        self.assertNotIn("<avi_hotword_ops>", p_agent)

        p_gen = build_single_hop_audio_system_prompt(
            mode="general",
            include_no_tools_note=False,
            include_anti_compression=True,
            has_personal_history=False,
        )
        self.assertNotIn(CODEX_NO_TOOLS_NOTE.strip(), p_gen)
        self.assertNotIn(GPT_ANTI_COMPRESSION_ADDENDUM.strip(), p_gen)
        self.assertNotIn(SINGLE_HOP_GENERAL_PERSONAL_HISTORY_GUIDANCE.strip(), p_gen)

        p_gen_hist = build_single_hop_audio_system_prompt(
            mode="general",
            has_personal_history=True,
        )
        self.assertIn(SINGLE_HOP_GENERAL_PERSONAL_HISTORY_GUIDANCE.strip(), p_gen_hist)
        self.assertIn("THIS current latest turn", SINGLE_HOP_MULTI_TURN_TASK_REMINDER)
        self.assertIn("no intelligible human speech", SINGLE_HOP_MULTI_TURN_TASK_REMINDER)

        # NoopRefiner forwards extended single-hop AsrResult metrics
        asr_res = AsrResult(
            text="hello",
            provider="codex-cli",
            model="gpt-6.3-astra",
            latency_ms=420,
            is_single_hop_refined=True,
            input_tokens=400,
            cached_input_tokens=300,
            output_tokens=20,
            reasoning_tokens=0,
            context_chars=1234,
            context_chunks=2,
            init_ms=150,
            lock_wait_ms=12,
            used_prior_session=True,
            thought_chunks=1,
            thought_chars=44,
        )
        ref_res = NoopRefiner().refine(asr_res)
        self.assertEqual(ref_res.used_fallback, "single_hop_passthrough")
        self.assertEqual(ref_res.init_ms, 150)
        self.assertEqual(ref_res.lock_wait_ms, 12)
        self.assertTrue(ref_res.used_prior_session)
        self.assertEqual(ref_res.thought_chunks, 1)
        self.assertEqual(ref_res.thought_chars, 44)

        # Mapping coercion preserves new AsrContext fields
        coerced = _coerce_context(
            {
                "mode": "general",
                "session_key": "codex:abc",
                "general_app_bucket": "bp:com.slack:slack",
                "origin_drifted": True,
                "isolate_session": True,
                "allow_fast": False,
                "general_history": ["[12-24 10:00 Slack] hello"],
            },
            env={"HOME": "/nonexistent-test-home"},
        )
        self.assertEqual(coerced.session_key, "codex:abc")
        self.assertEqual(coerced.general_app_bucket, "bp:com.slack:slack")
        self.assertTrue(coerced.origin_drifted)
        self.assertTrue(coerced.isolate_session)
        self.assertFalse(coerced.allow_fast)
        self.assertEqual(coerced.general_history, ("[12-24 10:00 Slack] hello",))

        # BaseAsrProvider defaults
        base = BaseAsrProvider(Config(), resolve_credentials(Config(), {}), env={})
        self.assertIsNone(base.max_chunk_concurrency)
        self.assertIsNone(base.close())

    def test_four_tier_audio_model_selection_and_catalog_parsing(self) -> None:
        raw_catalog = [
            {"id": "hidden-audio", "model": "hidden-audio", "hidden": True, "inputModalities": ["text", "audio"]},
            {"id": "img-only", "model": "img-only", "inputModalities": ["image"]},
            {"id": "default-text", "model": "gpt-6.1-terra", "isDefault": "true"},
            {
                "id": "gpt-6.3-astra",
                "model": "gpt-6.3-astra",
                "inputModalities": ["text", "audio", "AUDIO"],
                "isDefault": True,
                "supportedReasoningEfforts": ["low", "medium"],
            },
        ]
        parsed = _codex_parse_model_catalog(raw_catalog)
        self.assertEqual([m.model for m in parsed], ["gpt-6.1-terra", "gpt-6.3-astra"])
        self.assertEqual(parsed[0].input_modalities, ("text",))
        self.assertFalse(parsed[0].is_default)
        self.assertEqual(parsed[1].input_modalities, ("text", "audio"))
        self.assertTrue(parsed[1].is_default)

        # Tier 1: verified preferred list wins even when another audio model isDefault=True
        m_other_def = _CodexModelInfo("gpt-7-audio", "gpt-7-audio", "low", ("low",), ("text", "audio"), True)
        m_astra = _CodexModelInfo("gpt-6.3-astra", "gpt-6.3-astra", "medium", ("low", "medium"), ("text", "audio"), False)
        chosen, err_src, _ = select_audio_model_from_catalog([m_other_def, m_astra])
        self.assertEqual(err_src, "")
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen.model, "gpt-6.3-astra")

        # Tier 2: sole audio model selected automatically
        m_sole = _CodexModelInfo("gpt-7-lite", "gpt-7-lite", "low", ("low",), ("text", "audio"), False)
        m_text = _CodexModelInfo("gpt-6.1-terra", "gpt-6.1-terra", "low", ("low",), ("text",), True)
        chosen2, err_src2, _ = select_audio_model_from_catalog([m_text, m_sole])
        self.assertEqual(err_src2, "")
        assert chosen2 is not None
        self.assertEqual(chosen2.model, "gpt-7-lite")

        # Tier 3: multiple unknown audio models -> unique is_default=True wins
        m_a = _CodexModelInfo("gpt-7-a", "gpt-7-a", "low", ("low",), ("text", "audio"), False)
        m_b = _CodexModelInfo("gpt-7-b", "gpt-7-b", "low", ("low",), ("text", "audio"), True)
        chosen3, err_src3, _ = select_audio_model_from_catalog([m_a, m_b])
        self.assertEqual(err_src3, "")
        assert chosen3 is not None
        self.assertEqual(chosen3.model, "gpt-7-b")

        # Tier 4a: zero audio models -> no_audio_model
        chosen4a, err_src4a, _ = select_audio_model_from_catalog([m_text])
        self.assertIsNone(chosen4a)
        self.assertEqual(err_src4a, "no_audio_model")

        # Tier 4b: multiple unknown audio models with 0 or 2 defaults -> config (never blindly pick [0])
        m_b2 = _CodexModelInfo("gpt-7-b", "gpt-7-b", "low", ("low",), ("text", "audio"), False)
        chosen4b, err_src4b, _ = select_audio_model_from_catalog([m_a, m_b2])
        self.assertIsNone(chosen4b)
        self.assertEqual(err_src4b, "config")
        m_a_def = _CodexModelInfo("gpt-7-a", "gpt-7-a", "low", ("low",), ("text", "audio"), True)
        chosen4c, err_src4c, _ = select_audio_model_from_catalog([m_a_def, m_b])
        self.assertIsNone(chosen4c)
        self.assertEqual(err_src4c, "config")

        # Explicit model checks: missing or non-audio rejected with config
        chosen_ok, err_ok, _ = select_audio_model_from_catalog([m_text, m_a], "gpt-7-a", model_explicit=True)
        self.assertEqual(err_ok, "")
        assert chosen_ok is not None
        self.assertEqual(chosen_ok.model, "gpt-7-a")

        _, err_missing, _ = select_audio_model_from_catalog([m_astra], "gpt-9-missing", model_explicit=True)
        self.assertEqual(err_missing, "config")
        _, err_text_only, msg_text_only = select_audio_model_from_catalog([m_text, m_astra], "gpt-6.1-terra", model_explicit=True)
        self.assertEqual(err_text_only, "config")
        self.assertIn("does not support audio", msg_text_only)

        # Effort resolution through _codex_select_model_and_effort(require_audio=True)
        sel_m, sel_e = _codex_select_model_and_effort(
            [m_astra], "", model_explicit=False, requested_effort="", effort_explicit=False, require_audio=True
        )
        self.assertEqual((sel_m, sel_e), ("gpt-6.3-astra", "low"))

    def test_synchronous_turn_start_rpc_error_classification(self) -> None:
        e_ul = _codex_error_from_rpc_error(
            "turn/start",
            {"code": 429, "message": "ChatGPT usage limit reached", "data": {"type": "usage_limit_exceeded"}},
        )
        self.assertEqual(e_ul.source, "usage_limit")
        self.assertTrue(e_ul.persistent)
        self.assertIn("chatgpt.com/settings/usage", str(e_ul))

        e_auth = _codex_error_from_rpc_error(
            "turn/start",
            {"code": 401, "message": "not_logged_in"},
        )
        self.assertEqual(e_auth.source, "auth")
        self.assertEqual(e_auth.cli_state, "not_logged_in")
        self.assertTrue(e_auth.persistent)

        e_auth_msg = _codex_error_from_rpc_error(
            "turn/start",
            {"code": -32000, "message": "Authentication failed: token expired"},
        )
        self.assertEqual(e_auth_msg.source, "auth")
        self.assertTrue(e_auth_msg.persistent)

        e_no_audio = _codex_error_from_rpc_error(
            "turn/start",
            {"code": -32602, "message": "audio modality is not supported by this model"},
        )
        self.assertEqual(e_no_audio.source, "no_audio_model")
        self.assertTrue(e_no_audio.persistent)

        e_cfg = _codex_error_from_rpc_error(
            "turn/start",
            {"code": -32602, "message": "unsupported_value for effort"},
        )
        self.assertEqual(e_cfg.source, "config")
        self.assertTrue(e_cfg.persistent)

        e_transient = _codex_error_from_rpc_error(
            "turn/start",
            {"code": 503, "message": "service unavailable"},
        )
        self.assertEqual(e_transient.source, "status")
        self.assertFalse(e_transient.persistent)


class TestCodexCliAudioProviderEndToEnd(unittest.TestCase):
    def test_provider_factory_mp3_32k_wav_fallback_and_200k_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(
                td_path, {"replies": ["第一段转写结果。", "第二段回退结果。"]}
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov = create_asr_provider(cfg, env=env, runtime_dir=rt_dir)
            self.assertIsInstance(prov, CodexCliAudioProvider)
            self.assertTrue(prov.single_hop)
            with mock.patch(
                "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                return_value="/usr/bin/ffmpeg",
            ):
                self.assertEqual(prov.max_chunk_sec, 610.0)
            with mock.patch(
                "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                side_effect=AudioError("ffmpeg binary not found"),
            ):
                self.assertEqual(prov.max_chunk_sec, CODEX_CLI_ASR_MAX_CHUNK_SEC)
            self.assertEqual(prov.max_chunk_concurrency, 1)

            try:
                large_wav = _make_wav_bytes(3.5)
                big_ctx_block = "<session_reference_log read_only=\"true\">\n" + ("A" * 60_000) + "\n</session_reference_log>"
                ctx = AsrContext(
                    mode="agent",
                    single_hop_prepared=True,
                    manual_hotwords_loaded=True,
                    context_blocks=("<vocabulary_hints read_only=\"true\">\nCodex\n</vocabulary_hints>", big_ctx_block),
                    session_key="codex:sess-1",
                )
                with mock.patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", return_value=b"FAKE_MP3") as enc:
                    res1 = prov.transcribe(large_wav, context=ctx)
                    self.assertEqual(enc.call_args.kwargs["bitrate_kbps"], 32)
                self.assertEqual(res1.text, "第一段转写结果。")
                self.assertTrue(res1.is_single_hop_refined)
                self.assertEqual(res1.model, "gpt-6.3-astra")
                self.assertEqual(res1.input_tokens, 400)
                self.assertEqual(res1.context_chars, len(big_ctx_block))

                # Second turn: ffmpeg fails -> WAV fallback; same session_key reuses thread without re-sending 60K block
                with mock.patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", return_value=None):
                    res2 = prov.transcribe(large_wav, context=ctx)
                self.assertEqual(res2.text, "第二段回退结果。")
                self.assertEqual(res2.cached_input_tokens, 120)

                events = _read_log(log_path)
                thread_starts = [e for e in events if e["event"] == "thread/start"]
                turn_starts = [e for e in events if e["event"] == "turn/start"]
                self.assertEqual(len(thread_starts), 1)
                self.assertEqual(len(turn_starts), 2)
                # Turn 1 has 60K context block + mp3 data URL + reminder
                t1_input = turn_starts[0]["params"]["input"]  # type: ignore[index]
                self.assertEqual(len(t1_input), 3)
                self.assertGreater(len(t1_input[0]["text"]), 60_000)
                self.assertEqual(t1_input[1]["type"], "audio")
                self.assertTrue(t1_input[1]["url"].startswith("data:audio/mp3;base64,"))
                self.assertEqual(t1_input[2]["text"], SINGLE_HOP_MULTI_TURN_TASK_REMINDER)
                # Turn 2 reuses thread with WAV fallback and skips unchanged 60K context
                t2_input = turn_starts[1]["params"]["input"]  # type: ignore[index]
                self.assertEqual(turn_starts[1]["threadId"], turn_starts[0]["threadId"])
                self.assertEqual(len(t2_input), 2)
                self.assertTrue(t2_input[0]["url"].startswith("data:audio/wav;base64,"))
                self.assertEqual(
                    base64.b64decode(t2_input[0]["url"].split(",", 1)[1]),
                    large_wav,
                )
            finally:
                prov.close()

    def test_general_thread_initial_history_warm_skip_and_secret_drop_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(
                td_path,
                {
                    "replies": [
                        "第一句通用口述。",
                        "第二句继续聊这个话题。",
                        "我的密钥是 sk-secret-abcdef123456 请保存。",
                        "第四句应该恢复之前干净的通用历史。",
                    ]
                },
            )
            cfg = Config(
                asr=AsrConfig(provider="codex-cli", max_retries=0),
                refiner=RefinerConfig(
                    general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                ),
            )
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                wav = _make_wav_bytes(0.15)
                # Turn 1 (cold): seeds initial clean <personal_dictation_log> from two-hop/disk history
                ctx1 = AsrContext(
                    mode="general",
                    single_hop_prepared=True,
                    manual_hotwords_loaded=True,
                    context_blocks=("<vocabulary_hints read_only=\"true\">\nCodex\n</vocabulary_hints>",),
                    general_history=("[12-24 10:00 WeChat] 之前两跳聊过星河计划",),
                )
                r1 = prov.transcribe(wav, context=ctx1)
                self.assertEqual(r1.text, "第一句通用口述。")

                # Turn 2 (warm): general_history grew on disk, MUST reuse same thread and NOT resend <personal_dictation_log>
                ctx2 = AsrContext(
                    mode="general",
                    single_hop_prepared=True,
                    manual_hotwords_loaded=True,
                    context_blocks=("<vocabulary_hints read_only=\"true\">\nCodex\n</vocabulary_hints>",),
                    general_history=(
                        "[12-24 10:00 WeChat] 之前两跳聊过星河计划\n\n[12-24 10:01 WeChat] 第一句通用口述。",
                    ),
                )
                r2 = prov.transcribe(wav, context=ctx2)
                self.assertEqual(r2.text, "第二句继续聊这个话题。")

                # Turn 3 (warm -> hits secret!): delivers text normally, drops thread slot & immediately unsubscribes on live worker
                r3 = prov.transcribe(wav, context=ctx2)
                self.assertIn("sk-secret-abcdef123456", r3.text)
                self.assertEqual(len(prov._engine._threads), 0)
                self.assertEqual(len(prov._engine._pending_unsubscribes), 0)
                unsubs_after_t3 = [e for e in _read_log(log_path) if e["event"] == "thread/unsubscribe"]
                self.assertTrue(any(u["threadId"] == "thr-1" for u in unsubs_after_t3))

                # Turn 4 (cold rebuild after secret drop): unsubscribes old thread, creates new thread with clean history
                ctx4 = AsrContext(
                    mode="general",
                    single_hop_prepared=True,
                    manual_hotwords_loaded=True,
                    context_blocks=("<vocabulary_hints read_only=\"true\">\nCodex\n</vocabulary_hints>",),
                    general_history=(
                        "[12-24 10:00 WeChat] 之前两跳聊过星河计划\n\n"
                        "[12-24 10:01 WeChat] 第一句通用口述。\n\n"
                        "[12-24 10:02 WeChat] 第二句继续聊这个话题。",
                    ),
                )
                r4 = prov.transcribe(wav, context=ctx4)
                self.assertEqual(r4.text, "第四句应该恢复之前干净的通用历史。")

                events = _read_log(log_path)
                thread_starts = [e for e in events if e["event"] == "thread/start"]
                turn_starts = [e for e in events if e["event"] == "turn/start"]
                unsubs = [e for e in events if e["event"] == "thread/unsubscribe"]
                self.assertEqual(len(thread_starts), 2)
                self.assertEqual(len(turn_starts), 4)
                # Turns 1, 2, 3 shared thr-1; Turn 4 ran on fresh thr-2 after unsubscribing thr-1
                self.assertEqual(turn_starts[0]["threadId"], "thr-1")
                self.assertEqual(turn_starts[1]["threadId"], "thr-1")
                self.assertEqual(turn_starts[2]["threadId"], "thr-1")
                self.assertEqual(turn_starts[3]["threadId"], "thr-2")
                self.assertTrue(any(u["threadId"] == "thr-1" for u in unsubs))

                # Turn 1 injected initial <personal_dictation_log>
                t1_texts = [p["text"] for p in turn_starts[0]["params"]["input"] if p["type"] == "text"]  # type: ignore[index]
                self.assertTrue(
                    any('<personal_dictation_log read_only="true">' in t and "星河计划" in t for t in t1_texts)
                )
                # Turn 2 skipped <personal_dictation_log> completely (only [audio, reminder] -> prefix cache preserved!)
                t2_input = turn_starts[1]["params"]["input"]  # type: ignore[index]
                self.assertEqual(len(t2_input), 2)
                self.assertEqual(t2_input[0]["type"], "audio")
                t2_texts = [p["text"] for p in t2_input if p["type"] == "text"]
                self.assertFalse(any('<personal_dictation_log read_only="true">' in t for t in t2_texts))
                # Turn 4 re-seeded clean <personal_dictation_log> (without the secret!)
                t4_texts = [p["text"] for p in turn_starts[3]["params"]["input"] if p["type"] == "text"]  # type: ignore[index]
                self.assertTrue(
                    any('<personal_dictation_log read_only="true">' in t and "第二句继续聊这个话题" in t for t in t4_texts)
                )
                self.assertFalse(any("sk-secret-abcdef123456" in t for t in t4_texts))
            finally:
                prov.close()

    def test_thread_isolation_scope_app_disabled_drifted_and_unbound_agent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(
                td_path, {"replies": ["a1", "a2", "b1", "drifted", "unbound1", "unbound2"]}
            )
            cfg = Config(
                asr=AsrConfig(provider="codex-cli", max_retries=0),
                refiner=RefinerConfig(
                    general_history=GeneralHistoryConfig(enabled=True, scope="app"),
                ),
            )
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                wav = _make_wav_bytes(0.15)
                prov.transcribe(wav, context=AsrContext(mode="general", general_app_bucket="bp:com.slack:slack"))
                prov.transcribe(wav, context=AsrContext(mode="general", general_app_bucket="bp:com.slack:slack"))
                prov.transcribe(wav, context=AsrContext(mode="general", general_app_bucket="bp:com.apple.mail:mail"))
                # origin_drifted -> stateless and no personal_dictation_log
                prov.transcribe(
                    wav,
                    context=AsrContext(
                        mode="general",
                        general_app_bucket="bp:com.slack:slack",
                        origin_drifted=True,
                        general_history=("[12-24 10:00 Slack] should not inject",),
                    ),
                )
                # Unbound agent (empty session_key) -> stateless every turn
                prov.transcribe(wav, context=AsrContext(mode="agent", session_key=""))
                prov.transcribe(wav, context=AsrContext(mode="agent", session_key=""))

                events = _read_log(log_path)
                turn_starts = [e for e in events if e["event"] == "turn/start"]
                self.assertEqual(turn_starts[0]["threadId"], turn_starts[1]["threadId"])
                self.assertNotEqual(turn_starts[1]["threadId"], turn_starts[2]["threadId"])
                self.assertNotEqual(turn_starts[3]["threadId"], turn_starts[0]["threadId"])
                t4_texts = [p["text"] for p in turn_starts[3]["params"]["input"] if p["type"] == "text"]  # type: ignore[index]
                self.assertFalse(any("should not inject" in t for t in t4_texts))
                self.assertNotEqual(turn_starts[4]["threadId"], turn_starts[5]["threadId"])
            finally:
                prov.close()

    def test_fast_passthrough_and_selftest_probe_never_inherit_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(td_path, {"replies": ["fast ok", "isolated ok"]})
            cfg = Config(
                asr=AsrConfig(provider="codex-cli", max_retries=0),
                refiner=RefinerConfig(provider="off", fast=True),
            )
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                # probe_ping: handshake-only (zero turns, verifies audio model listed)
                st, _ms, detail = prov.probe_ping(timeout_sec=10.0)
                self.assertEqual(st, "OK")
                self.assertIn("audio model=gpt-6.3-astra/low", detail)

                wav = _make_wav_bytes(0.15)
                # Regular turn inherits user-enabled fast=True
                prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:s1"))
                # isolate_session=True (selftest_wav) NEVER inherits fast and NEVER reuses thread
                prov.transcribe(
                    wav,
                    context=AsrContext(mode="agent", session_key="codex:s1", isolate_session=True),
                )

                events = _read_log(log_path)
                turn_starts = [e for e in events if e["event"] == "turn/start"]
                self.assertEqual(len(turn_starts), 2)
                self.assertEqual(turn_starts[0]["params"].get("serviceTierForTurn"), "priority")  # type: ignore[union-attr]
                self.assertNotIn("serviceTierForTurn", turn_starts[1]["params"])  # type: ignore[operator]
                self.assertNotEqual(turn_starts[0]["threadId"], turn_starts[1]["threadId"])
            finally:
                prov.close()

    def test_silence_empty_output_echo_rejection_and_fail_fast_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # 1. Silence returns empty text without retry and keeps worker alive
            _, log_path, env, rt_dir = _setup_fake_codex(
                td_path,
                {"replies": ["", "正常识别文本。", "<task_reminder>echoed</task_reminder>"]},
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=2))
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                wav = _make_wav_bytes(0.15)
                r_empty = prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:s1"))
                self.assertEqual(r_empty.text, "")
                self.assertEqual(r_empty.retries, 0)
                self.assertTrue(all(not s.thread_id for s in prov._engine._threads.values()))

                r_ok = prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:s1"))
                self.assertEqual(r_ok.text, "正常识别文本。")
                # Turn 2 started a fresh thread rather than reusing the unsubscribed silence thread
                log_evs = _read_log(log_path)
                t_events = [e for e in log_evs if e["event"] == "turn/start"]
                self.assertNotEqual(t_events[0]["threadId"], t_events[1]["threadId"])
                self.assertTrue(
                    any(
                        e["event"] == "thread/unsubscribe" and e["threadId"] == t_events[0]["threadId"]
                        for e in log_evs
                    )
                )

                # Protocol echo fails fast with retry_kind="never"
                with self.assertRaises(AsrError) as cm_echo:
                    prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:s1"))
                self.assertEqual(cm_echo.exception.retry_kind, "never")
                self.assertIn("protocol block", str(cm_echo.exception))
            finally:
                prov.close()

            # 2. Synchronous usage_limit fails fast, records runtime_status, never retries
            td_ul = td_path / "ul"
            td_ul.mkdir()
            _, log_ul, env_ul, rt_ul = _setup_fake_codex(
                td_ul,
                {
                    "turn_start_rpc_errors": [
                        {
                            "code": 429,
                            "message": "usage limit reached; payload=data:audio/mp3;base64,SUQzSECRET",
                            "data": {"type": "usage_limit"},
                        }
                    ]
                },
            )
            prov_ul = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_ul), env=env_ul, runtime_dir=rt_ul)
            try:
                with self.assertRaises(AsrError) as cm_ul:
                    prov_ul.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_ul.exception.retry_kind, "never")
                self.assertEqual(cm_ul.exception.retries_used, 0)
                self.assertNotIn("SUQzSECRET", str(cm_ul.exception))
                rt = prov_ul.runtime_status()
                self.assertIsNotNone(rt)
                assert rt is not None
                self.assertFalse(rt.ready)
                self.assertEqual(rt.status_category, "usage_limit")
                self.assertEqual(len([e for e in _read_log(log_ul) if e["event"] == "turn/start"]), 1)
            finally:
                prov_ul.close()

            # 3. Tool sentinel fail-closed + transient retry recovery
            td_tool = td_path / "tool"
            td_tool.mkdir()
            _, _, env_tool, rt_tool = _setup_fake_codex(td_tool, {"emit_tool_on_turn": 1})
            prov_tool = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_tool), env=env_tool, runtime_dir=rt_tool)
            try:
                with self.assertRaises(AsrError) as cm_tool:
                    prov_tool.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_tool.exception.retry_kind, "never")
                self.assertIn("disallowed tool", str(cm_tool.exception))
            finally:
                prov_tool.close()

            td_retry = td_path / "retry"
            td_retry.mkdir()
            _, _, env_retry, rt_retry = _setup_fake_codex(
                td_retry, {"fail_turn_once": True, "replies": ["ignored", "重试成功。"]}
            )
            prov_retry = CodexCliAudioProvider(
                cfg,
                resolve_credentials(cfg, env_retry),
                env=env_retry,
                runtime_dir=rt_retry,
                sleep_fn=lambda _s: None,
            )
            try:
                r_retried = prov_retry.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(r_retried.text, "重试成功。")
                self.assertEqual(r_retried.retries, 1)
            finally:
                prov_retry.close()

    def test_no_audio_model_and_lifecycle_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(
                td_path,
                {
                    "models": [
                        {
                            "id": "gpt-6.1-terra",
                            "model": "gpt-6.1-terra",
                            "inputModalities": ["text"],
                            "isDefault": True,
                            "supportedReasoningEfforts": ["low"],
                        }
                    ]
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                st, _, detail = prov.probe_ping(timeout_sec=10.0)
                self.assertEqual(st, "FAIL")
                self.assertIn("no audio-capable", detail)

                with self.assertRaises(AsrError) as cm:
                    prov.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm.exception.retry_kind, "never")
                rt = prov.runtime_status()
                self.assertIsNotNone(rt)
                assert rt is not None
                self.assertEqual(rt.status_category, "no_audio_model")
                self.assertEqual(rt.state, "error")
            finally:
                prov.close()

            # Constructor conflicts & top-level transcribe closes provider cleanly
            for bad_cfg in (
                Config(asr=AsrConfig(provider="codex-cli", base_url="https://x.test")),
                Config(asr=AsrConfig(provider="codex-cli", api_key_env="KEY")),
                Config(asr=AsrConfig(provider="codex-cli"), refiner=RefinerConfig(force_on_single_hop=True)),
            ):
                with self.assertRaises(ConfigError):
                    CodexCliAudioProvider(bad_cfg, resolve_credentials(bad_cfg, env), env=env)

            td_top = td_path / "top"
            td_top.mkdir()
            _, _, env_top, _ = _setup_fake_codex(td_top, {"replies": ["top-level ok"]})
            cfg_top = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            seen_statuses: list[CodexRuntimeStatus] = []
            prov2 = CodexCliAudioProvider(cfg_top, resolve_credentials(cfg_top, env_top), env=env_top, runtime_dir=td_top / "rt")
            try:
                prov2.set_runtime_status_listener(seen_statuses.append)
                prov2.prepare_session()
                # Wait briefly via direct transcribe which acquires worker lock
                r_top = prov2.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(r_top.text, "top-level ok")
                self.assertGreaterEqual(prov2.evict_connections(), 0)
            finally:
                prov2.close()

            # Top-level transcribe() convenience entry closes provider without ResourceWarning
            r_conv = transcribe(_make_wav_bytes(0.15), cfg_top, env=env_top)
            self.assertEqual(r_conv.text, "top-level ok")

    def test_agent_secret_drop_general_disabled_and_edge_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(
                td_path,
                {
                    "replies": [
                        "先看 refiner.py。",
                        "临时凭证 Bearer secret_token_987654。",
                        "继续改代码。",
                    ]
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                wav = _make_wav_bytes(0.15)
                # Empty wav returns empty result immediately
                r0 = prov.transcribe(b"")
                self.assertEqual(r0.text, "")
                # Pre-cancelled returns empty result immediately
                tok = CancelToken()
                tok.cancel("cancelled")
                r_can = prov.transcribe(wav, cancel_token=tok)
                self.assertEqual(r_can.text, "")
                # Expired deadline raises fail-fast AsrError
                with self.assertRaises(AsrError) as cm_dl:
                    prov.transcribe(wav, deadline=0.0)
                self.assertEqual(cm_dl.exception.retry_kind, "never")

                # Agent mode secret-drop guardrail: delivers secret text, drops thread, next turn cold-rebuilds
                ctx = AsrContext(mode="agent", session_key="claude:s99")
                r1 = prov.transcribe(wav, context=ctx)
                self.assertEqual(r1.text, "先看 refiner.py。")
                r2 = prov.transcribe(wav, context=ctx)
                self.assertIn("Bearer secret_token_987654", r2.text)
                self.assertEqual(len(prov._engine._threads), 0)
                r3 = prov.transcribe(wav, context=ctx)
                self.assertEqual(r3.text, "继续改代码。")

                events = _read_log(log_path)
                turns = [e for e in events if e["event"] == "turn/start"]
                self.assertEqual(turns[0]["threadId"], turns[1]["threadId"])
                self.assertNotEqual(turns[1]["threadId"], turns[2]["threadId"])
                unsubs = [e for e in events if e["event"] == "thread/unsubscribe"]
                self.assertTrue(any(u["threadId"] == turns[0]["threadId"] for u in unsubs))
            finally:
                prov.close()

            # general_history.enabled=False: stateless and omits personal history guidance/blocks
            td_off = td_path / "gh_off"
            td_off.mkdir()
            _, log_off, env_off, rt_off = _setup_fake_codex(td_off, {"replies": ["g1", "g2"]})
            cfg_off = Config(
                asr=AsrConfig(provider="codex-cli", max_retries=0),
                refiner=RefinerConfig(general_history=GeneralHistoryConfig(enabled=False)),
            )
            prov_off = CodexCliAudioProvider(cfg_off, resolve_credentials(cfg_off, env_off), env=env_off, runtime_dir=rt_off)
            try:
                wav = _make_wav_bytes(0.15)
                ctx_g = AsrContext(mode="general", general_history=("[12-24 10:00 App] hidden",))
                prov_off.transcribe(wav, context=ctx_g)
                prov_off.transcribe(wav, context=ctx_g)
                ev_off = _read_log(log_off)
                ts_off = [e for e in ev_off if e["event"] == "thread/start"]
                self.assertEqual(len(ts_off), 2)
                self.assertNotIn("personal_dictation_log", ts_off[0]["params"]["baseInstructions"])  # type: ignore[index]
            finally:
                prov_off.close()

            # Missing codex CLI & unsafe CODEX_BIN fail fast with runtime_status
            env_miss = {"HOME": str(td_path), "PATH": ""}
            prov_miss = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_miss), env=env_miss, runtime_dir=rt_dir)
            try:
                with self.assertRaises(AsrError) as cm_miss:
                    prov_miss.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_miss.exception.retry_kind, "never")
                rt_m = prov_miss.runtime_status()
                assert rt_m is not None
                self.assertEqual(rt_m.status_category, "missing_cli")
            finally:
                prov_miss.close()

            prov_unsafe = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_miss), env=env_miss, runtime_dir=rt_dir)
            try:
                with (
                    mock.patch(
                        "agent_voice_input.refiner_codex_cli.inspect_codex_bin",
                        return_value=(None, "unsupported .bat wrapper"),
                    ),
                    self.assertRaises(AsrError) as cm_u,
                ):
                    prov_unsafe.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_u.exception.retry_kind, "never")
                rt_u = prov_unsafe.runtime_status()
                assert rt_u is not None
                self.assertEqual(rt_u.status_category, "config_error")
            finally:
                prov_unsafe.close()


class TestCodexCliAudioStage2Integration(unittest.TestCase):
    def test_conservative_zero_key_auto_routing_and_explain(self) -> None:
        from agent_voice_input.config import (
            build_codex_cli_audio_quota_estimate,
            explain_pipeline_selection,
            format_codex_cli_audio_quota_notice,
            inspect_local_cli_refiner_unsafe_error,
            select_asr_provider,
        )
        from agent_voice_input.refiner import resolve_pipeline_snapshot

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            codex_ok = {"state": "chatgpt", "bin": "/fake/codex"}
            oauth_none = {
                "connected": False,
                "status": "not_configured",
                "permissions_ok": True,
                "storage_error": "",
            }
            oauth_connected = {
                "exists": True,
                "connected": True,
                "status": "connected",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": True,
                "active_profile": "default",
                "account_sub": "sub-1",
            }
            empty_env = {"HOME": str(td_path), "PATH": ""}

            # 1. Activates when zero ASR keys + auto refiner + no OAuth + force_on_single_hop=False + chatgpt
            cfg_auto = Config()
            creds_empty = resolve_credentials(cfg_auto, empty_env)
            self.assertEqual(
                select_asr_provider(
                    cfg_auto,
                    creds_empty,
                    empty_env,
                    oauth_status=oauth_none,
                    codex_cli_status=codex_ok,
                ),
                "codex-cli",
            )
            pipe = explain_pipeline_selection(
                cfg_auto,
                creds_empty,
                empty_env,
                oauth_status=oauth_none,
                codex_cli_status=codex_ok,
            )
            self.assertEqual(pipe["asr"]["provider"], "codex-cli")
            self.assertTrue(pipe["asr"]["ready"])
            self.assertTrue(pipe["asr"]["single_hop"])
            self.assertEqual(pipe["asr"]["api"], "codex-app-server")
            self.assertEqual(pipe["asr"]["codex_cli_state"], "chatgpt")
            self.assertEqual(pipe["asr"]["codex_cli_bin"], "/fake/codex")
            self.assertFalse(pipe["asr"]["fast"])
            self.assertEqual(pipe["asr"]["quota_estimate"]["billing"], "chatgpt_subscription")
            self.assertEqual(pipe["asr"]["quota_estimate"]["weekly_share_pct_by_plan"]["prolite"], 13)
            self.assertTrue(pipe["refiner"]["bypassed"])

            # 2. Also activates when explicit refiner.provider="codex-cli" and no OAuth lock
            cfg_ref_codex = Config(refiner=RefinerConfig(provider="codex-cli"))
            self.assertEqual(
                select_asr_provider(
                    cfg_ref_codex,
                    creds_empty,
                    empty_env,
                    oauth_status=oauth_none,
                    codex_cli_status=codex_ok,
                ),
                "codex-cli",
            )

            # 3. Conservative yield cases: NEVER overrides existing ASR key, OAuth, explicit Refiner, or hints
            env_or = {**empty_env, "OPENROUTER_API_KEY": "dummy-or-key"}
            self.assertEqual(
                select_asr_provider(
                    cfg_auto,
                    resolve_credentials(cfg_auto, env_or),
                    env_or,
                    oauth_status=oauth_none,
                    codex_cli_status=codex_ok,
                ),
                "openrouter",
            )
            for label, bad_cfg, bad_oauth, bad_codex in (
                ("oauth_locked", cfg_auto, oauth_connected, codex_ok),
                ("force_on_single_hop", Config(refiner=RefinerConfig(force_on_single_hop=True)), oauth_none, codex_ok),
                ("explicit_refiner_deepseek", Config(refiner=RefinerConfig(provider="deepseek")), oauth_none, codex_ok),
                ("explicit_refiner_off", Config(refiner=RefinerConfig(provider="off")), oauth_none, codex_ok),
                ("explicit_asr_model", Config(asr=AsrConfig(model="gpt-transcribe")), oauth_none, codex_ok),
                ("explicit_asr_api", Config(asr=AsrConfig(api="chat-completions")), oauth_none, codex_ok),
                ("codex_not_logged_in", cfg_auto, oauth_none, {"state": "not_logged_in"}),
                ("codex_other_auth", cfg_auto, oauth_none, {"state": "other_auth"}),
                ("codex_missing", cfg_auto, oauth_none, {"state": "missing_cli"}),
                ("codex_none", cfg_auto, oauth_none, None),
            ):
                with self.subTest(case=label):
                    self.assertNotEqual(
                        select_asr_provider(
                            bad_cfg,
                            creds_empty,
                            empty_env,
                            oauth_status=bad_oauth,
                            codex_cli_status=bad_codex,
                        ),
                        "codex-cli",
                    )

            # 4. Explicit asr.provider="codex-cli" explain states + unsafe CODEX_BIN even when refiner=off
            cfg_exp = Config(asr=AsrConfig(provider="codex-cli"), refiner=RefinerConfig(provider="off"))
            for st_name, expected_sub in (
                ("missing_cli", "not found"),
                ("not_logged_in", "not logged in"),
                ("other_auth", "ChatGPT subscription"),
                ("skipped", "skipped"),
                ("error", "probe failed"),
            ):
                p_st = explain_pipeline_selection(
                    cfg_exp,
                    creds_empty,
                    empty_env,
                    oauth_status=oauth_none,
                    codex_cli_status={"state": st_name},
                )
                self.assertFalse(p_st["asr"]["ready"])
                self.assertIn(expected_sub, p_st["asr"]["reason"])

            with mock.patch(
                "agent_voice_input.config.inspect_codex_bin",
                return_value=(None, "relative path rejected"),
            ):
                unsafe = inspect_local_cli_refiner_unsafe_error(cfg_exp, empty_env, creds=creds_empty)
                self.assertIsNotNone(unsafe)
                assert unsafe is not None
                self.assertEqual(unsafe[:2], ("codex-cli", "CODEX_BIN"))
                p_unsafe = explain_pipeline_selection(
                    cfg_exp,
                    creds_empty,
                    empty_env,
                    oauth_status=oauth_none,
                    codex_cli_status={"state": "error"},
                )
                self.assertFalse(p_unsafe["asr"]["ready"])
                self.assertEqual(p_unsafe["asr"]["unsafe_cli_var"], "CODEX_BIN")
                self.assertIn("relative path rejected", p_unsafe["asr"]["unsafe_cli_error"])

            # 5. Quota notice formatting + resolve_pipeline_snapshot end-to-end
            notice = format_codex_cli_audio_quota_notice(build_codex_cli_audio_quota_estimate("prolite"))
            self.assertIn("13%", notice)
            self.assertIn("60%+", notice)
            self.assertIn("38%", notice)
            self.assertIn("180%+", notice)
            self.assertIn("microsoft/mai-transcribe-2.5", notice)

            _, _, env_fake, _ = _setup_fake_codex(td_path, {})
            snap = resolve_pipeline_snapshot(cfg_auto, env=env_fake)
            self.assertEqual(snap.asr_provider, "codex-cli")
            snap_exp = snap.explain(cfg_auto, env_fake)
            self.assertEqual(snap_exp["asr"]["provider"], "codex-cli")
            self.assertTrue(snap_exp["asr"]["ready"])

    def test_serial_chunk_concurrency_and_run_pipeline_once_selftest(self) -> None:
        from agent_voice_input.asr_base import AsrResult, BaseAsrProvider
        from agent_voice_input.daemon_pipeline import _transcribe_wav_chunks, run_pipeline_once
        from agent_voice_input.platform_common import ForegroundWindow

        # 1. Verify _transcribe_wav_chunks honors max_chunk_concurrency = 1 and aggregates metrics
        in_flight = 0
        max_in_flight = 0
        lock = threading.Lock()

        class _SerialAsr(BaseAsrProvider):
            provider_name = "codex-cli"
            single_hop = True
            max_chunk_sec = 180.0
            max_chunk_concurrency = 1

            def __init__(self) -> None:
                self.calls = 0

            def transcribe(self, wav_bytes: bytes, **kwargs: object) -> AsrResult:
                nonlocal in_flight, max_in_flight
                with lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    idx = self.calls
                    self.calls += 1
                try:
                    time.sleep(0.02)
                    return AsrResult(
                        text=f"chunk-{idx}",
                        provider="codex-cli",
                        model="gpt-6.3-astra",
                        latency_ms=10,
                        is_single_hop_refined=True,
                        input_tokens=100,
                        cached_input_tokens=40,
                        output_tokens=15,
                        init_ms=5 if idx == 0 else 0,
                        lock_wait_ms=3,
                        used_prior_session=(idx == 0),
                        thought_chunks=1,
                        thought_chars=8,
                    )
                finally:
                    with lock:
                        in_flight -= 1

        from agent_voice_input.audio_proc import WavChunkInfo

        serial_asr = _SerialAsr()
        wav = _make_wav_bytes(0.15)
        fake_chunks = [
            WavChunkInfo(i, i * 0.15, (i + 1) * 0.15, 0.15, "pause_300ms", -50.0, -45.0, wav)
            for i in range(3)
        ]
        with mock.patch(
            "agent_voice_input.daemon_pipeline.inspect_wav_chunks",
            return_value=fake_chunks,
        ):
            res, chunk_cnt, _chunk_secs = _transcribe_wav_chunks(
                wav,
                eff_asr=serial_asr,
                asr_ctx=AsrContext(mode="agent", session_key="codex:s1"),
                floor_dbfs=-45.0,
                max_chunk_sec=0.1,
            )
        self.assertEqual(chunk_cnt, 3)
        self.assertEqual(max_in_flight, 1)
        self.assertEqual(res.text, "chunk-0 chunk-1 chunk-2")
        self.assertEqual(res.init_ms, 5)
        self.assertEqual(res.lock_wait_ms, 9)
        self.assertTrue(res.used_prior_session)
        self.assertEqual(res.thought_chunks, 3)
        self.assertEqual(res.thought_chars, 24)

        # 2. run_pipeline_once with codex-cli single-hop uses NoopRefiner, isolates selftest & disables fast
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(td_path, {"replies": ["自检语音通过。"]})
            cfg = Config(
                asr=AsrConfig(provider="codex-cli", max_retries=0),
                refiner=RefinerConfig(provider="auto", fast=True),
            )
            # Make a voiced 0.6s sine WAV that passes the speech gate
            sr = 16000
            n = int(sr * 0.6)
            samples = array.array("h", [int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(n)])
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(samples.tobytes())
            voiced_wav = buf.getvalue()

            out = run_pipeline_once(
                voiced_wav,
                cfg=cfg,
                env=env,
                runtime_dir=rt_dir,
                origin_window=ForegroundWindow(1, "Notes", "Notes"),
                audio_source="selftest_wav",
                dry_run=True,
                isolate_refiner_session=True,
                resolved_asr_provider="codex-cli",
                allow_fast=False,
            )
            self.assertTrue(out.ok)
            self.assertEqual(out.final_text, "自检语音通过。")
            self.assertIsNotNone(out.refined)
            assert out.refined is not None
            self.assertEqual(out.refined.used_fallback, "single_hop_passthrough")
            events = _read_log(log_path)
            turns = [e for e in events if e["event"] == "turn/start"]
            self.assertEqual(len(turns), 1)
            self.assertNotIn("serviceTierForTurn", turns[0]["params"])  # type: ignore[operator]

    def test_daemon_lifecycle_general_history_bidirectional_and_status_sync(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance
        from agent_voice_input.general_history import GeneralHistoryStore
        from agent_voice_input.general_history_store import (
            GeneralHistoryPersistence,
            compute_receiver_fingerprint,
        )
        from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome
        from agent_voice_input.refiner import NoopRefiner

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(
                td_path,
                {
                    "replies": [
                        "单跳第一句干净口述。",
                        "单跳第二句延续话题。",
                        "临时口述密钥 sk-secret-abcdef123456 别落库。",
                        "单跳第四句恢复干净历史。",
                    ]
                },
            )
            # Pre-seed history.json as if written by two-stage codex-cli refiner!
            gh_cfg = GeneralHistoryConfig(enabled=True, scope="global", persist="always")
            cfg = Config(
                asr=AsrConfig(provider="codex-cli", max_retries=0),
                refiner=RefinerConfig(
                    provider="auto",
                    general_history=gh_cfg,
                ),
            )
            fp_two_stage = compute_receiver_fingerprint(provider="codex-cli", base_url="")
            seed_store = GeneralHistoryStore(gh_cfg)
            seed_store.append("之前两跳讨论过星河计划。", process="WeChat", bundle_id="com.tencent.xinWeChat")
            pers = GeneralHistoryPersistence(env=env)
            try:
                self.assertTrue(
                    pers.startup_after_lock(
                        enabled=True,
                        persist_mode="always",
                        store=seed_store,
                        receiver_fingerprint=fp_two_stage,
                    )
                )
                self.assertTrue(pers.save_snapshot(seed_store, receiver_fingerprint=fp_two_stage))
            finally:
                pers.close_and_release()

            delivered_texts: list[str] = []

            class _FakePlat:
                def get_foreground_window(self) -> ForegroundWindow:
                    return ForegroundWindow(101, "WeChat", "聊天", bundle_id="com.tencent.xinWeChat")

                def deliver_text(self, text: str, **kwargs: object) -> PasteOutcome:
                    bc = kwargs.get("before_commit")
                    if callable(bc) and not bc():
                        return PasteOutcome(False, False, "cancelled", "WeChat", False)
                    delivered_texts.append(text)
                    return PasteOutcome(True, True, "ok", "WeChat", True)

                def show_hud(self, *a: object, **kw: object) -> None:
                    pass

                def hide_hud(self, *a: object, **kw: object) -> None:
                    pass

                def beep(self, *a: object, **kw: object) -> None:
                    pass

                def shim_health(self) -> tuple[bool, str]:
                    return True, ""

                def close(self, **_kw: object) -> None:
                    pass

            # Build voiced WAV
            sr = 16000
            n = int(sr * 0.6)
            samples = array.array("h", [int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(n)])
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(samples.tobytes())
            voiced_wav = buf.getvalue()

            def _run_utt(daemon: VoiceInputDaemon, seq_id: int, win_obj: ForegroundWindow) -> None:
                task = _QueuedUtterance(
                    seq_id=seq_id,
                    raw_wav=voiced_wav,
                    audio_source="avfoundation",
                    origin_win=win_obj,
                    cancel_token=CancelToken(),
                    silent_hud=True,
                )
                with daemon._commit_cv:
                    daemon._enqueue_utterance_locked(task)
                    done = daemon._commit_cv.wait_for(lambda: task.commit_done, timeout=15.0)
                self.assertTrue(done, f"utterance {seq_id} timed out")

            d = VoiceInputDaemon(cfg, env=env, runtime_dir=rt_dir, platform=_FakePlat())
            try:
                # 1. Single-process guarantee: refiner is NoopRefiner, fingerprint matches two-stage codex-cli
                self.assertIsInstance(d.refiner, NoopRefiner)
                self.assertTrue(d._asr_key_ready)
                self.assertEqual(d._general_history_fingerprint, fp_two_stage)
                self.assertTrue(d._startup_general_history_after_lock())
                assert d.general_history is not None
                win = ForegroundWindow(101, "WeChat", "聊天", bundle_id="com.tencent.xinWeChat")

                # Run 4 utterances through real daemon pipeline workers & commit gate
                for seq in (1, 2, 3, 4):
                    _run_utt(d, seq, win)
                self.assertEqual(delivered_texts[0], "单跳第一句干净口述。")
                self.assertEqual(delivered_texts[1], "单跳第二句延续话题。")
                self.assertIn("sk-secret-abcdef123456", delivered_texts[2])
                self.assertEqual(delivered_texts[3], "单跳第四句恢复干净历史。")

                # Verify GeneralHistoryStore has Turn 0 (two-stage), Turn 1, Turn 2, Turn 4 — NEVER Turn 3 secret!
                chunks = d.general_history.snapshot(process="WeChat", bundle_id="com.tencent.xinWeChat")
                joined_hist = "\n".join(chunks)
                self.assertIn("之前两跳讨论过星河计划", joined_hist)
                self.assertIn("单跳第一句干净口述", joined_hist)
                self.assertIn("单跳第二句延续话题", joined_hist)
                self.assertIn("单跳第四句恢复干净历史", joined_hist)
                self.assertNotIn("sk-secret-abcdef123456", joined_hist)

                # Verify thread reuse on turns 1-3 and fresh rebuild on turn 4 with clean history
                events = _read_log(log_path)
                turns = [e for e in events if e["event"] == "turn/start"]
                self.assertEqual(len(turns), 4)
                self.assertEqual(turns[0]["threadId"], turns[1]["threadId"])
                self.assertEqual(turns[1]["threadId"], turns[2]["threadId"])
                self.assertNotEqual(turns[2]["threadId"], turns[3]["threadId"])
                t4_texts = [p["text"] for p in turns[3]["params"]["input"] if p["type"] == "text"]  # type: ignore[index]
                self.assertTrue(any("单跳第二句延续话题" in t for t in t4_texts))
                self.assertFalse(any("sk-secret-abcdef123456" in t for t in t4_texts))

                # 2. Bidirectional runtime_status sync onto active_pipeline["asr"]
                assert isinstance(d.asr_provider, CodexCliAudioProvider)
                d.asr_provider._engine._record_runtime_status(
                    ready=False,
                    state="error",
                    status_category="usage_limit",
                    reason="ChatGPT usage limit reached",
                    model="gpt-6.3-astra",
                )
                d._sync_codex_cli_asr_pipeline_status(d.asr_provider)
                self.assertFalse(d.active_pipeline["asr"]["ready"])
                self.assertEqual(d.active_pipeline["asr"]["status_category"], "usage_limit")

                d.asr_provider._engine._record_runtime_status(
                    ready=True,
                    state="chatgpt",
                    status_category="",
                    reason="ok",
                    model="gpt-6.3-astra",
                    plan_type="prolite",
                )
                d._sync_codex_cli_asr_pipeline_status(d.asr_provider)
                self.assertTrue(d.active_pipeline["asr"]["ready"])
                self.assertEqual(d.active_pipeline["asr"]["plan_type"], "prolite")
                self.assertEqual(d.active_pipeline["asr"]["quota_estimate"]["plan_type"], "prolite")

                # 3. Power resume calls evict_connections on asr_provider
                with mock.patch.object(d.asr_provider, "evict_connections", return_value=1) as ev_mock:
                    d._handle_power_resume()
                    ev_mock.assert_called_once()

                # 4. _asr_users deferred close protection
                closed_flag = False
                orig_close = d.asr_provider.close

                def _tracked_close() -> None:
                    nonlocal closed_flag
                    closed_flag = True
                    orig_close()

                d.asr_provider.close = _tracked_close  # type: ignore[method-assign]
                d._acquire_asr_user()
                d.close()
                self.assertFalse(closed_flag)
                d._release_asr_user()
                self.assertTrue(closed_flag)
            finally:
                d.close()

    def test_daemon_auto_oauth_hot_reload_pauses_auto_codex_audio(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(td_path, {})

            class _MinPlat:
                def show_hud(self, *a: object, **kw: object) -> None:
                    pass

                def close(self, **_kw: object) -> None:
                    pass

            # Auto codex-cli audio pauses cleanly if OAuth later locks auto
            d_auto = VoiceInputDaemon(Config(), env=env, runtime_dir=rt_dir / "r1", platform=_MinPlat())
            try:
                self.assertEqual(d_auto.active_pipeline["asr"]["provider"], "codex-cli")
                self.assertTrue(d_auto.active_pipeline["asr"]["ready"])
                oauth_connected = {
                    "exists": True,
                    "connected": True,
                    "status": "connected",
                    "permissions_ok": True,
                    "storage_error": "",
                    "has_required_scope": True,
                    "active_profile": "default",
                    "account_sub": "sub-new",
                }
                with (
                    mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_connected),
                    mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(1, 100, 100)),
                ):
                    d_auto._maybe_hot_reload_oauth_refiner()
                self.assertFalse(d_auto.active_pipeline["asr"]["ready"])
                self.assertIn("restart", d_auto.active_pipeline["asr"]["reason"].lower())
            finally:
                d_auto.close()

            # Explicit asr.provider="codex-cli" keeps OAuth hot-reload disabled
            d_exp = VoiceInputDaemon(
                Config(asr=AsrConfig(provider="codex-cli")),
                env=env,
                runtime_dir=rt_dir / "r2",
                platform=_MinPlat(),
            )
            try:
                self.assertFalse(d_exp._oauth_hot_reload_enabled)
            finally:
                d_exp.close()

    def test_cli_quota_notices_opt_in_tip_doctor_ping_and_status(self) -> None:
        import contextlib
        import io as _io
        import json as _json

        from agent_voice_input.cli import _format_status_human
        from agent_voice_input.cli_common import (
            _format_codex_cli_audio_opt_in_tip,
            _format_codex_cli_audio_quota_notice,
            _format_pipeline_rows,
        )
        from agent_voice_input.cli_doctor import _cmd_doctor
        from agent_voice_input.cli_ping import _probe_stage_ping
        from agent_voice_input.cli_setup import _cmd_init

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(td_path, {})
            cfg_auto = Config()
            cfg_fast = Config(asr=AsrConfig(provider="codex-cli"), refiner=RefinerConfig(fast=True))

            # 1. _probe_stage_ping for stage="asr", provider="codex-cli": zero turns & fast=False
            st, _ms, detail = _probe_stage_ping(
                stage="asr",
                provider="codex-cli",
                cfg=cfg_fast,
                creds=resolve_credentials(cfg_fast, env),
                env=env,
                base_url="",
                transport=None,
                cache={},
                timeout_sec=10.0,
                target_model="gpt-6.3-astra",
            )
            self.assertEqual(st, "OK")
            self.assertIn("audio model=gpt-6.3-astra/low", detail)
            self.assertEqual(len([e for e in _read_log(log_path) if e["event"] == "turn/start"]), 0)

            # 2. _format_pipeline_rows & _format_status_human
            pipe_ready = {
                "asr": {
                    "configured_provider": "auto",
                    "provider": "codex-cli",
                    "model": "gpt-6.3-astra",
                    "effort": "low",
                    "single_hop": True,
                    "ready": True,
                    "fast": True,
                    "quota_estimate": {
                        "billing": "chatgpt_subscription",
                        "weekly_share_pct_by_plan": {"prolite": 13, "plus": 60},
                        "recommended_heavy_asr": {
                            "provider": "openrouter",
                            "model": "microsoft/mai-transcribe-2.5",
                        },
                    },
                },
                "refiner": {"configured_provider": "auto", "provider": "codex-cli", "bypassed": True},
            }
            rows_ready = _format_pipeline_rows(pipe_ready, include_effort=True, show_auto_source=True)
            self.assertTrue(any("local codex CLI login" in r and "fast" in r for r in rows_ready))
            status_lines = _format_status_human({"ok": True, "pid": 123, "state": "idle", "pipeline": pipe_ready})
            self.assertTrue(any(line.startswith("Quota") and "ProLite" in line for line in status_lines))

            pipe_unready = {
                "asr": {
                    "provider": "codex-cli",
                    "model": "gpt-6.3-astra",
                    "ready": False,
                    "status_category": "no_audio_model",
                },
                "refiner": {"configured_provider": "off", "provider": "off"},
            }
            rows_unready = _format_pipeline_rows(pipe_unready)
            self.assertTrue(any("no audio-capable model" in r for r in rows_unready))
            self.assertFalse(any("missing API key" in r for r in rows_unready))

            # 3. doctor --json & doctor --ping with zero-key auto codex-cli audio
            out_buf = _io.StringIO()
            with (
                mock.patch("agent_voice_input.cli_doctor._doctor_check_platform", lambda _st: None),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_env_and_ffmpeg", lambda _st: None),
                contextlib.redirect_stdout(out_buf),
            ):
                rc = _cmd_doctor(cfg_auto, env, ping=True, as_json=True)
            self.assertEqual(rc, 0)
            rep = _json.loads(out_buf.getvalue())
            self.assertEqual(rep["asr"]["provider"], "codex-cli")
            self.assertTrue(rep["asr"]["ready"])
            self.assertEqual(rep["pipeline"]["asr"]["quota_estimate"]["billing"], "chatgpt_subscription")
            self.assertEqual(rep["ping"]["asr"]["status"], "OK")
            self.assertTrue(any("[asr]       INFO" in ln and "ProLite" in ln for ln in rep["lines"]))

            # 4. Opt-in tip when Stage 2 refiner (e.g. deepseek) is configured without an ASR key
            pipe_opt_in = {
                "asr": {"configured_provider": "auto", "provider": "dashscope", "ready": False},
                "refiner": {"configured_provider": "deepseek", "provider": "deepseek", "ready": True},
            }
            tip = _format_codex_cli_audio_opt_in_tip(
                pipe_opt_in,
                cfg=Config(refiner=RefinerConfig(provider="deepseek")),
                env=env,
                codex_cli_status={"state": "chatgpt"},
            )
            self.assertIsNotNone(tip)
            assert tip is not None
            self.assertIn('provider = "codex-cli"', tip)
            self.assertIsNone(_format_codex_cli_audio_quota_notice(pipe_opt_in))

            # 5. init prints Quota when zero-key codex-cli audio is active
            init_home = td_path / "init_home"
            init_home.mkdir()
            env_init = {**env, "HOME": str(init_home), "AGENT_VOICE_INPUT_HOME": str(init_home / ".avi")}
            init_buf = _io.StringIO()
            with (
                mock.patch("agent_voice_input.cli_setup._init_linux_desktop_shortcuts", lambda *a, **kw: None),
                contextlib.redirect_stdout(init_buf),
            ):
                rc_init = _cmd_init(env=env_init, setup_hotkey=False)
            self.assertEqual(rc_init, 0)
            self.assertIn("Quota", init_buf.getvalue())
            self.assertIn("ProLite", init_buf.getvalue())

    def test_cross_chunk_secret_concatenation_evicts_and_unsubscribes_audio_thread(self) -> None:
        from agent_voice_input.daemon_pipeline import _transcribe_wav_chunks

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(
                td_path,
                {
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "next clean utterance",
                    ]
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                # 2 voiced bursts separated by silence so inspect_wav_chunks splits into 2 chunks at max_chunk_sec=0.35
                sr = 16000
                voiced = struct.pack("<h", 1400) * int(sr * 0.25)
                silence = struct.pack("<h", 0) * int(sr * 0.35)
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(sr)
                    wf.writeframes(voiced + silence + voiced)
                two_chunk_wav = buf.getvalue()

                ctx = AsrContext(mode="agent", session_key="codex:sec-split")
                merged_res, n_chunks, _ = _transcribe_wav_chunks(
                    two_chunk_wav,
                    eff_asr=prov,
                    asr_ctx=ctx,
                    floor_dbfs=-50.0,
                    max_chunk_sec=0.5,
                )
                self.assertEqual(n_chunks, 2)
                self.assertIn("Bearer eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890", merged_res.text)
                # Thread slot must be evicted and immediately unsubscribed on live worker
                self.assertEqual(len(prov._engine._threads), 0)
                self.assertEqual(len(prov._engine._pending_unsubscribes), 0)
                evs_mid = _read_log(log_path)
                self.assertTrue(
                    any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs_mid)
                )

                # Subsequent clean utterance cold-starts thr-2
                r_next = prov.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r_next.text, "next clean utterance")
                turns = [e for e in _read_log(log_path) if e["event"] == "turn/start"]
                self.assertEqual(len(turns), 3)
                self.assertEqual(turns[0]["threadId"], "thr-1")
                self.assertEqual(turns[1]["threadId"], "thr-1")
                self.assertEqual(turns[2]["threadId"], "thr-2")
            finally:
                prov.close()

    def test_general_history_eviction_epoch_triggers_audio_thread_cold_rebuild(self) -> None:
        from agent_voice_input.daemon_pipeline import _Stage1State, _execute_stage1
        from agent_voice_input.general_history import GeneralHistoryStore
        from agent_voice_input.platform_common import ForegroundWindow
        from agent_voice_input.session_ctx import SessionTracker

        for scope in ("global", "app"):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                _, log_path, env, rt_dir = _setup_fake_codex(
                    td_path, {"replies": ["turn1", "turn2", "turn3"]}
                )
                gh_cfg = GeneralHistoryConfig(enabled=True, scope=scope, max_chars=90, chunk_chars=45)
                cfg = Config(
                    asr=AsrConfig(provider="codex-cli", max_retries=0),
                    refiner=RefinerConfig(general_history=gh_cfg),
                )
                store = GeneralHistoryStore(gh_cfg)
                store.append("first old topic", process="WeChat", bundle_id="com.tencent.xinWeChat", ts=1700000000.0)
                prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
                tracker = SessionTracker(env=env, runtime_dir=rt_dir)
                win = ForegroundWindow(title="WeChat", process="WeChat", bundle_id="com.tencent.xinWeChat")
                wav = _make_wav_bytes(0.4)
                try:
                    def _run_stage1() -> None:
                        st = _Stage1State(t_total0=time.monotonic(), win=win)
                        _execute_stage1(
                            st,
                            wav,
                            cfg=cfg,
                            env=env,
                            tracker=tracker,
                            eff_asr=prov,
                            eff_refiner=NoopRefiner(),
                            platform=None,
                            origin_window=win,
                            window_title_override=None,
                            audio_source="live",
                            explicit_mode="general",
                            seq_id=1,
                            max_chunk_sec=None,
                            is_current_seq=None,
                            is_cancelled=None,
                            cancel_token=None,
                            cancel_check=None,
                            cancel_reason_fn=lambda: "",
                            archive_sink=None,
                            general_history=store,
                        )

                    # Turn 1 (cold, eviction_epoch=0)
                    _run_stage1()
                    # Append small entry without eviction (still eviction_epoch=0) -> warm reuse
                    store.append("second ok", process="WeChat", bundle_id="com.tencent.xinWeChat", ts=1700000060.0)
                    _, ep_before = store.snapshot_with_epoch(process="WeChat", bundle_id="com.tencent.xinWeChat")
                    self.assertEqual(ep_before, 0)
                    _run_stage1()

                    # Push enough chunks to evict oldest sealed chunk (eviction_epoch > 0) -> cold rebuild
                    for i in range(6):
                        store.append(
                            f"evict-push-{i}-payload-xxxxxxxxxx",
                            process="WeChat",
                            bundle_id="com.tencent.xinWeChat",
                            ts=1700000120.0 + i * 60.0,
                        )
                    _, ep_after = store.snapshot_with_epoch(process="WeChat", bundle_id="com.tencent.xinWeChat")
                    self.assertGreater(ep_after, 0)
                    _run_stage1()

                    evs = _read_log(log_path)
                    turns = [e for e in evs if e["event"] == "turn/start"]
                    self.assertEqual(len(turns), 3)
                    self.assertEqual(turns[0]["threadId"], "thr-1")
                    self.assertEqual(turns[1]["threadId"], "thr-1")
                    self.assertEqual(turns[2]["threadId"], "thr-2")
                    self.assertTrue(
                        any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs)
                    )
                    t3_texts = [p["text"] for p in turns[2]["params"]["input"] if p["type"] == "text"]  # type: ignore[index]
                    self.assertTrue(any("<personal_dictation_log" in t for t in t3_texts))
                    self.assertFalse(any("first old topic" in t for t in t3_texts))
                finally:
                    prov.close()
                    tracker.close()

    def test_explicit_codex_audio_with_bypassed_oauth_preserves_general_history(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon

        for ref_prov, oauth_st in (
            ("chatgpt", {"exists": False, "connected": False, "status": "not_configured", "permissions_ok": True, "storage_error": "", "has_required_scope": False, "active_profile": "", "account_sub": ""}),
            ("auto", {"exists": True, "connected": False, "status": "reauth_required", "permissions_ok": True, "storage_error": "", "has_required_scope": True, "active_profile": "default", "account_sub": ""}),
        ):
            with self.subTest(ref_prov=ref_prov), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                _, _, env, rt_dir = _setup_fake_codex(td_path, {})

                class _MinPlat:
                    def show_hud(self, *a: object, **kw: object) -> None:
                        pass

                    def close(self, **_kw: object) -> None:
                        pass

                cfg = Config(
                    asr=AsrConfig(provider="codex-cli"),
                    refiner=RefinerConfig(
                        provider=ref_prov,
                        general_history=GeneralHistoryConfig(enabled=True, persist="off"),
                    ),
                )
                with mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_st):
                    d = VoiceInputDaemon(cfg, env=env, runtime_dir=rt_dir, platform=_MinPlat())
                    try:
                        self.assertIsInstance(d.refiner, NoopRefiner)
                        ref, hist, _rec, _prof, _sub, _gen = d._acquire_pinned_utterance_context()
                        try:
                            self.assertIsNotNone(ref)
                            self.assertIsNotNone(hist)
                            self.assertIs(hist, d.general_history)
                        finally:
                            if ref is not None:
                                d._release_pinned_refiner(ref)
                    finally:
                        d.close()

    def test_oauth_pause_blocks_all_entry_points_and_survives_status_sync(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance
        from agent_voice_input.platform_common import ForegroundWindow

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, log_path, env, rt_dir = _setup_fake_codex(td_path, {"replies": ["首句成功。"]})
            hud_calls: list[tuple[str, str]] = []

            class _RecPlat:
                def hud(self, state: str, text: str = "", **_kw: object) -> None:
                    hud_calls.append((state, text))

                def beep(self, _k: str = "error") -> None:
                    pass

                def is_shim_ok(self) -> bool:
                    return True

                def close(self, **_kw: object) -> None:
                    pass

            d = VoiceInputDaemon(Config(), env=env, runtime_dir=rt_dir, platform=_RecPlat())
            try:
                wav = _make_wav_bytes(0.4)
                # 1. Establish ready runtime_status via real transcription
                r1 = d.asr_provider.transcribe(wav)
                self.assertEqual(r1.text, "首句成功。")
                self.assertTrue(d.asr_provider.runtime_status().ready)  # type: ignore[union-attr]
                turns_before_pause = len([e for e in _read_log(log_path) if e["event"] == "turn/start"])
                self.assertEqual(turns_before_pause, 1)

                # 2. Simulate ChatGPT OAuth login pausing zero-key auto codex-cli audio
                oauth_connected = {
                    "exists": True,
                    "connected": True,
                    "status": "connected",
                    "permissions_ok": True,
                    "storage_error": "",
                    "has_required_scope": True,
                    "active_profile": "default",
                    "account_sub": "sub-new",
                }
                with (
                    mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_connected),
                    mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(1, 100, 100)),
                ):
                    d._maybe_hot_reload_oauth_refiner()
                    self.assertTrue(d._codex_audio_paused_by_oauth)
                    self.assertFalse(d.active_pipeline["asr"]["ready"])

                    # 3. status IPC (which calls _sync_codex_cli_asr_pipeline_status) MUST NOT overwrite ready back to True
                    st_resp = d.handle_control({"cmd": "status"})
                    self.assertFalse(st_resp["pipeline"]["asr"]["ready"])
                    self.assertIn("restart", st_resp["pipeline"]["asr"]["reason"].lower())

                    # 4. Hotkey trigger blocked with config_drift HUD (never missing_asr_key)
                    hud_calls.clear()
                    hk_resp = d.handle_trigger("toggle", from_hotkey=True)
                    self.assertFalse(hk_resp["ok"])
                    self.assertEqual(hk_resp["ignored"], "config_drift")
                    self.assertTrue(any(st == "config_drift" for st, _ in hud_calls))
                    self.assertFalse(any(st == "missing_asr_key" for st, _ in hud_calls))

                    # 5. IPC toggle blocked as well (reset debounce timestamp to isolate pause check)
                    d._last_trigger_ts = -1e9
                    ipc_resp = d.handle_control({"cmd": "toggle"})
                    self.assertFalse(ipc_resp["ok"])
                    self.assertEqual(ipc_resp["ignored"], "config_drift")

                    # 6. selftest_wav blocked without calling ASR
                    wav_path = td_path / "st.wav"
                    wav_path.write_bytes(wav)
                    st_wav_resp = d.handle_control({"cmd": "selftest_wav", "wav_path": str(wav_path)})
                    self.assertFalse(st_wav_resp["ok"])
                    self.assertEqual(st_wav_resp["ignored"], "config_drift")

                    # 7. Already-queued utterance skips ASR & emits config_drift HUD
                    hud_calls.clear()
                    d._active_center_toast_until = 0.0
                    q_task = _QueuedUtterance(
                        seq_id=99,
                        raw_wav=wav,
                        origin_win=ForegroundWindow(title="Notes", process="Notes"),
                        no_paste=True,
                        silent_hud=False,
                        audio_source="live",
                        cancel_token=CancelToken(),
                        enqueued_ts=time.monotonic(),
                    )
                    d.run_utterance(q_task)
                    self.assertFalse(d.last_result.get("ok"))
                    self.assertIn("restart", str(d.last_result.get("error") or "").lower())
                    self.assertTrue(
                        any("restart" in txt.lower() for _st, txt in hud_calls),
                        f"expected restart HUD text, got {hud_calls}",
                    )
                    self.assertFalse(any(st == "missing_asr_key" for st, _ in hud_calls))

                # Zero additional codex-cli turns were executed after pause
                self.assertEqual(
                    len([e for e in _read_log(log_path) if e["event"] == "turn/start"]),
                    turns_before_pause,
                )
            finally:
                d.close()

    def test_explicit_codex_cli_startup_probe_failure_recovers_at_runtime(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(
                td_path,
                {
                    "login_status_rc": 1,
                    "login_status_stdout": "Not logged in\n",
                    "replies": ["登录后恢复成功。"],
                },
            )
            hud_calls: list[tuple[str, str]] = []

            class _MinPlat:
                def hud(self, state: str, text: str = "", **_kw: object) -> None:
                    hud_calls.append((state, text))

                def beep(self, _k: str = "error") -> None:
                    pass

                def close(self, **_kw: object) -> None:
                    pass

            cfg = Config(asr=AsrConfig(provider="codex-cli"))
            d = VoiceInputDaemon(cfg, env=env, runtime_dir=rt_dir, platform=_MinPlat())
            try:
                # Startup probe saw not_logged_in -> pipeline.asr.ready is False, BUT _asr_key_ready stays True
                self.assertEqual(d.active_pipeline["asr"]["provider"], "codex-cli")
                self.assertFalse(d.active_pipeline["asr"]["ready"])
                self.assertTrue(d._asr_key_ready)

                # Once user logs in, runtime transcription succeeds and syncs active_pipeline["asr"]["ready"] -> True
                r = d.asr_provider.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(r.text, "登录后恢复成功。")
                d._sync_codex_cli_asr_pipeline_status(d.asr_provider)
                self.assertTrue(d.active_pipeline["asr"]["ready"])
                self.assertFalse(any(st == "missing_asr_key" for st, _ in hud_calls))
            finally:
                d.close()

    def test_oauth_logout_hot_reload_preserves_dashscope_asr_metadata(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(td_path, {})

            class _MinPlat:
                def show_hud(self, *a: object, **kw: object) -> None:
                    pass

                def close(self, **_kw: object) -> None:
                    pass

            oauth_connected = {
                "exists": True,
                "connected": True,
                "status": "connected",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": True,
                "active_profile": "default",
                "account_sub": "sub-1",
            }
            oauth_logged_out = {
                "exists": False,
                "connected": False,
                "status": "logged_out",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": False,
                "active_profile": "",
                "account_sub": "",
            }
            with (
                mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_connected),
                mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(1, 10, 10)),
            ):
                d = VoiceInputDaemon(Config(), env=env, runtime_dir=rt_dir, platform=_MinPlat())
            try:
                self.assertEqual(d.asr_provider.provider_name, "dashscope")
                self.assertFalse(d._asr_key_ready)
                with (
                    mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_logged_out),
                    mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(1, 20, 20)),
                ):
                    reloaded = d._maybe_hot_reload_oauth_refiner(allow_codex_probe=True)
                self.assertTrue(reloaded)
                self.assertEqual(d.active_pipeline["asr"]["provider"], "dashscope")
                self.assertFalse(d.active_pipeline["asr"]["ready"])
                self.assertFalse(d.active_pipeline["asr"]["single_hop"])
                self.assertNotEqual(d.active_pipeline["asr"]["api"], "codex-app-server")
                self.assertNotIn("quota_estimate", d.active_pipeline["asr"])
                self.assertEqual(d.active_pipeline["refiner"]["provider"], "codex-cli")
                self.assertFalse(d.active_pipeline["refiner"]["bypassed"])
            finally:
                d.close()

    def test_sync_400_oversized_non_persistent_async_no_audio_and_pre_response_tool_sentinel(self) -> None:
        from agent_voice_input.refiner_codex_cli import _codex_error_from_turn_failed

        # 1. Sync 400 / -32602 single-utterance oversized error -> persistent=False (no config_error / cooldown)
        for msg in (
            "context_length_exceeded: maximum context length reached",
            "payload_too_large: request entity too large",
        ):
            err_ov = _codex_error_from_rpc_error("turn/start", {"code": -32602, "message": msg})
            self.assertFalse(err_ov.persistent)
            self.assertEqual(err_ov.source, "config")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            (td_path / "ov").mkdir(exist_ok=True)
            _, log_ov, env_ov, rt_ov = _setup_fake_codex(
                td_path / "ov",
                {
                    "turn_start_rpc_errors": [
                        None,
                        {"code": 400, "message": "context_length_exceeded: prompt is too long"},
                    ],
                    "replies": ["ok first"],
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=2))
            prov_ov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_ov), env=env_ov, runtime_dir=rt_ov)
            try:
                self.assertEqual(prov_ov.transcribe(_make_wav_bytes(0.15)).text, "ok first")
                self.assertTrue(prov_ov.runtime_status().ready)  # type: ignore[union-attr]
                with self.assertRaises(AsrError) as cm_ov:
                    prov_ov.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_ov.exception.retry_kind, "never")
                self.assertEqual(cm_ov.exception.retries_used, 0)
                # runtime_status must remain ready=True (NOT poisoned into config_error)
                rt_after = prov_ov.runtime_status()
                self.assertIsNotNone(rt_after)
                assert rt_after is not None
                self.assertTrue(rt_after.ready)
                self.assertEqual(rt_after.status_category, "")
                self.assertEqual(prov_ov._engine._prewarm_retry_after, 0.0)
                self.assertEqual(len([e for e in _read_log(log_ov) if e["event"] == "turn/start"]), 2)
            finally:
                prov_ov.close()

            # 2. Async turn/completed failed with unsupported audio -> no_audio_model, zero retries
            async_err_unit = _codex_error_from_turn_failed(
                {"error": {"message": "audio modality is not supported by this model"}},
                require_audio=True,
            )
            self.assertEqual(async_err_unit.source, "no_audio_model")
            self.assertTrue(async_err_unit.persistent)

            (td_path / "async_no_aud").mkdir()
            _, log_na, env_na, rt_na = _setup_fake_codex(
                td_path / "async_no_aud",
                {
                    "async_turn_failed_errors": [
                        {"codexErrorInfo": "invalid_request", "message": "audio modality is not supported"}
                    ]
                },
            )
            prov_na = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_na), env=env_na, runtime_dir=rt_na)
            try:
                with self.assertRaises(AsrError) as cm_na:
                    prov_na.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_na.exception.retry_kind, "never")
                self.assertEqual(cm_na.exception.retries_used, 0)
                self.assertEqual(len([e for e in _read_log(log_na) if e["event"] == "turn/start"]), 1)
                rt_na_st = prov_na.runtime_status()
                self.assertIsNotNone(rt_na_st)
                assert rt_na_st is not None
                self.assertFalse(rt_na_st.ready)
                self.assertEqual(rt_na_st.status_category, "no_audio_model")
            finally:
                prov_na.close()

            # 3. Pre-response tool event before turn/start RPC error or missing turn_id -> immediate fail-closed tool error, 0 retries
            for after_mode in ("rpc_error", "missing_turn_id"):
                sub_dir = td_path / f"pre_tool_{after_mode}"
                sub_dir.mkdir()
                _, log_pt, env_pt, rt_pt = _setup_fake_codex(
                    sub_dir,
                    {
                        "emit_tool_before_turn_start_response": 1,
                        "after_pre_response_tool": after_mode,
                    },
                )
                prov_pt = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_pt), env=env_pt, runtime_dir=rt_pt)
                try:
                    with self.assertRaises(AsrError) as cm_pt:
                        prov_pt.transcribe(_make_wav_bytes(0.15))
                    self.assertEqual(cm_pt.exception.retry_kind, "never")
                    self.assertEqual(cm_pt.exception.retries_used, 0)
                    self.assertIn("disallowed tool", str(cm_pt.exception))
                    self.assertEqual(len([e for e in _read_log(log_pt) if e["event"] == "turn/start"]), 1)
                finally:
                    prov_pt.close()

    def test_doctor_start_and_init_codex_cli_unsafe_bin_and_unready_hints(self) -> None:
        import argparse
        import contextlib
        import io as _io
        import json as _json

        from agent_voice_input.cli_doctor import _cmd_doctor
        from agent_voice_input.cli_run import _cmd_start, _format_start_unready_asr_warning
        from agent_voice_input.cli_setup import _cmd_init

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env_ok, rt_dir_ok = _setup_fake_codex(td_path, {})

            # 1. Unsafe CODEX_BIN on ASR must NOT poison Stage 2 agy/deepseek checks, ping, or JSON bypassed flag
            env_bad = {
                **env_ok,
                "CODEX_BIN": "./relative_bad.bat",
                "DEEPSEEK_API_KEY": "sk-deepseek-valid-test-key",
            }
            for ref_prov in ("agy", "deepseek"):
                out_buf = _io.StringIO()
                ping_calls: list[str] = []

                def _spy_ping(**kw: object) -> tuple[str, int, str]:
                    ping_calls.append(f"{kw.get('stage')}:{kw.get('provider')}")
                    return "OK", 1, "OK"

                cfg_bad = Config(asr=AsrConfig(provider="codex-cli"), refiner=RefinerConfig(provider=ref_prov))
                with (
                    mock.patch("agent_voice_input.cli_doctor._doctor_check_platform", lambda _st: None),
                    mock.patch("agent_voice_input.cli_doctor._doctor_check_env_and_ffmpeg", lambda _st: None),
                    mock.patch("agent_voice_input.cli_ping._probe_stage_ping", side_effect=_spy_ping),
                    contextlib.redirect_stdout(out_buf),
                ):
                    rc = _cmd_doctor(cfg_bad, env_bad, ping=True, as_json=True)
                self.assertEqual(rc, 1)
                rep = _json.loads(out_buf.getvalue())
                self.assertTrue(rep["refiner"]["bypassed"])
                self.assertTrue(rep["pipeline"]["refiner"]["bypassed"])
                self.assertEqual(ping_calls, [])
                self.assertFalse(any("AGY_BIN" in ln for ln in rep["lines"]))
                self.assertFalse(any("force_on_single_hop=true" in ln for ln in rep["lines"]))

            # 2. Running daemon with codex-cli ASR ready=False (e.g. usage_limit) must NOT trigger missing-key drift
            fake_daemon_status = {
                "ok": True,
                "pid": 4321,
                "state": "idle",
                "version": "0.29.0",
                "shim_ok": True,
                "pipeline": {
                    "asr": {
                        "provider": "codex-cli",
                        "model": "gpt-6.3-astra",
                        "ready": False,
                        "status_category": "usage_limit",
                        "reason": "usage limit reached",
                    },
                    "refiner": {"configured_provider": "auto", "provider": "codex-cli", "bypassed": True},
                },
            }
            doc_buf = _io.StringIO()
            with (
                mock.patch("agent_voice_input.cli_doctor._doctor_check_platform", lambda _st: None),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_env_and_ffmpeg", lambda _st: None),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=fake_daemon_status),
                contextlib.redirect_stdout(doc_buf),
            ):
                _cmd_doctor(Config(), env_ok, ping=False, as_json=True)
            doc_rep = _json.loads(doc_buf.getvalue())
            self.assertFalse(doc_rep["daemon"]["config_drift"])
            self.assertNotIn("no Stage 1 ASR key loaded", doc_rep["daemon"].get("config_drift_reason", ""))
            self.assertFalse(any("force_on_single_hop=true" in ln for ln in doc_rep["lines"]))

            start_buf = _io.StringIO()
            ns = argparse.Namespace(
                config=None, asr=None, asr_model=None, asr_api=None, asr_effort=None,
                refiner=None, refiner_model=None, refiner_api=None, refiner_effort=None, effort=None,
            )
            rt_dir_ok.mkdir(parents=True, exist_ok=True)
            env_start = {**env_ok, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir_ok)}
            with (
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=fake_daemon_status),
                contextlib.redirect_stdout(start_buf),
            ):
                rc_st = _cmd_start(ns, env_start, cfg=Config())
            self.assertEqual(rc_st, 0)
            self.assertNotIn("no Stage 1 ASR key loaded", start_buf.getvalue())

            # 3. Unready explicit codex-cli ASR -> start warning & init print codex login/doctor guidance (never .env API key)
            warn_txt = _format_start_unready_asr_warning(
                Config(asr=AsrConfig(provider="codex-cli")),
                env_ok,
                {"asr": {"provider": "codex-cli", "codex_cli_state": "not_logged_in", "ready": False}},
            )
            self.assertIn("codex login", warn_txt)
            self.assertNotIn(".env", warn_txt)

            td_unready = td_path / "unready_init"
            td_unready.mkdir()
            _, _, env_unready, _ = _setup_fake_codex(
                td_unready, {"login_status_rc": 1, "login_status_stdout": "Not logged in\n"}
            )
            env_init_unready = {
                **env_unready,
                "HOME": str(td_unready),
                "AGENT_VOICE_INPUT_HOME": str(td_unready / ".avi"),
            }
            init_unready_buf = _io.StringIO()
            with (
                mock.patch("agent_voice_input.cli_setup._init_linux_desktop_shortcuts", lambda *a, **kw: None),
                contextlib.redirect_stdout(init_unready_buf),
            ):
                rc_init_u = _cmd_init(asr_provider="codex-cli", env=env_init_unready, setup_hotkey=False)
            self.assertEqual(rc_init_u, 0)
            init_u_out = init_unready_buf.getvalue()
            self.assertIn("codex login", init_u_out)
            self.assertNotIn("add 1 Stage 1 speech key", init_u_out)

    def test_p0_1_three_chunk_cross_secret_evicts_immediately_and_on_cancel(self) -> None:
        from agent_voice_input.asr_base import _prepare_single_hop_audio as real_prep_audio
        from agent_voice_input.cancel import OperationCancelled
        from agent_voice_input.daemon_pipeline import _transcribe_wav_chunks

        def _make_three_chunk_wav() -> bytes:
            sr = 16000
            voiced = struct.pack("<h", 1400) * int(sr * 0.20)
            silence = struct.pack("<h", 0) * int(sr * 0.25)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(voiced + silence + voiced + silence + voiced)
            return buf.getvalue()

        three_wav = _make_three_chunk_wav()
        ctx = AsrContext(mode="agent", session_key="codex:sec-3chunk")

        # Case A: 3 chunks complete normally -> chunk 2 immediately evicts thr-1 BEFORE chunk 3 runs
        with tempfile.TemporaryDirectory() as td:
            _, log_a, env_a, rt_a = _setup_fake_codex(
                Path(td),
                {
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "clean third chunk",
                    ]
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov_a = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_a), env=env_a, runtime_dir=rt_a)
            try:
                res_a, n_a, _ = _transcribe_wav_chunks(
                    three_wav,
                    eff_asr=prov_a,
                    asr_ctx=ctx,
                    floor_dbfs=-50.0,
                    max_chunk_sec=0.5,
                )
                self.assertEqual(n_a, 3)
                self.assertIn("clean third chunk", res_a.text)
                evs_a = _read_log(log_a)
                turns_a = [e for e in evs_a if e["event"] == "turn/start"]
                self.assertEqual([t["threadId"] for t in turns_a], ["thr-1", "thr-1", "thr-2"])
                self.assertTrue(
                    any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs_a)
                )
            finally:
                prov_a.close()

        # Case B: chunk 2 completes secret concatenation, chunk 3 cancelled during audio compression
        with tempfile.TemporaryDirectory() as td:
            _, log_b, env_b, rt_b = _setup_fake_codex(
                Path(td),
                {
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "after cancel clean",
                    ]
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov_b = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_b), env=env_b, runtime_dir=rt_b)
            try:
                tok_b = CancelToken()
                prep_calls = [0]

                def _cancel_on_third_prep(*a: object, **kw: object) -> tuple[bytes, str]:
                    prep_calls[0] += 1
                    if prep_calls[0] == 3:
                        tok_b.cancel("user_cancel")
                        return b"", "wav"
                    return real_prep_audio(*a, **kw)  # type: ignore[arg-type]

                with mock.patch("agent_voice_input.asr_providers._prepare_single_hop_audio", side_effect=_cancel_on_third_prep):
                    with self.assertRaises(OperationCancelled):
                        _transcribe_wav_chunks(
                            three_wav,
                            eff_asr=prov_b,
                            asr_ctx=ctx,
                            floor_dbfs=-50.0,
                            max_chunk_sec=0.5,
                            cancel_token=tok_b,
                        )
                self.assertEqual(len(prov_b._engine._threads), 0)
                evs_b = _read_log(log_b)
                self.assertTrue(
                    any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs_b)
                )
                r_after = prov_b.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r_after.text, "after cancel clean")
                turns_b = [e for e in _read_log(log_b) if e["event"] == "turn/start"]
                self.assertEqual([t["threadId"] for t in turns_b], ["thr-1", "thr-1", "thr-2"])
            finally:
                prov_b.close()

        # Case C: chunk 3 raises error after chunk 2 formed cross-chunk secret -> thr-1 already evicted
        with tempfile.TemporaryDirectory() as td:
            _, log_c, env_c, rt_c = _setup_fake_codex(
                Path(td),
                {
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "after err clean",
                    ],
                    "turn_start_rpc_errors": [
                        None,
                        None,
                        {"code": 400, "message": "audio payload too large"},
                    ],
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov_c = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_c), env=env_c, runtime_dir=rt_c)
            try:
                with self.assertRaises(AsrError):
                    _transcribe_wav_chunks(
                        three_wav,
                        eff_asr=prov_c,
                        asr_ctx=ctx,
                        floor_dbfs=-50.0,
                        max_chunk_sec=0.5,
                    )
                self.assertTrue(all(not s.thread_id for s in prov_c._engine._threads.values()))
                evs_c = _read_log(log_c)
                self.assertTrue(
                    any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs_c)
                )
                turns_c = [e for e in evs_c if e["event"] == "turn/start"]
                self.assertEqual([t["threadId"] for t in turns_c], ["thr-1", "thr-1", "thr-2"])
            finally:
                prov_c.close()

    def test_p1_1_queued_utterance_waiting_on_stage1_aborts_on_oauth_pause(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance
        from agent_voice_input.platform_common import ForegroundWindow

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(td_path, {"replies": ["第一句。"]})
            oauth_none = {
                "exists": False,
                "connected": False,
                "status": "not_configured",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": False,
                "active_profile": "",
                "account_sub": "",
            }
            oauth_connected = {
                "exists": True,
                "connected": True,
                "status": "connected",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": True,
                "active_profile": "default",
                "account_sub": "sub-wait",
            }
            hud_calls: list[tuple[str, str]] = []

            class _MinPlat:
                def hud(self, state: str, text: str = "", **_kw: object) -> None:
                    hud_calls.append((state, text))

                def beep(self, _k: str = "error") -> None:
                    pass

                def close(self, **_kw: object) -> None:
                    pass

            with (
                mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_none),
                mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(0, 0, 0)),
            ):
                d = VoiceInputDaemon(Config(), env=env, runtime_dir=rt_dir, platform=_MinPlat())
            try:
                asr_entered = threading.Event()
                release_asr1 = threading.Event()
                asr_calls: list[int] = []
                real_transcribe = d.asr_provider.transcribe

                def _blocking_transcribe(*a: object, **kw: object) -> AsrResult:
                    asr_calls.append(1)
                    if len(asr_calls) == 1:
                        asr_entered.set()
                        release_asr1.wait(timeout=5.0)
                    return real_transcribe(*a, **kw)  # type: ignore[arg-type]

                task2_past_gate = threading.Event()
                from agent_voice_input import daemon as daemon_mod

                real_audio_gate = daemon_mod._execute_audio_gate

                def _tracking_gate(*a: object, **kw: object) -> bool:
                    ok = real_audio_gate(*a, **kw)
                    if asr_entered.is_set():
                        task2_past_gate.set()
                    return ok

                wav = _make_wav_bytes(0.35)
                task1 = _QueuedUtterance(
                    seq_id=1,
                    raw_wav=wav,
                    origin_win=ForegroundWindow(title="Notes", process="Notes"),
                    no_paste=True,
                    silent_hud=False,
                    audio_source="live",
                    cancel_token=CancelToken(),
                    enqueued_ts=time.monotonic(),
                )
                task2 = _QueuedUtterance(
                    seq_id=2,
                    raw_wav=wav,
                    origin_win=ForegroundWindow(title="Notes", process="Notes"),
                    no_paste=True,
                    silent_hud=False,
                    audio_source="live",
                    cancel_token=CancelToken(),
                    enqueued_ts=time.monotonic(),
                )
                with d._lock:
                    d._pipeline_tasks.append(task1)
                    d._pipeline_tasks.append(task2)

                task2_waiting_cv = threading.Event()
                real_cv_wait = d._commit_cv.wait

                def _tracking_cv_wait(*a: object, **kw: object) -> bool:
                    if task2_past_gate.is_set() and not task2_waiting_cv.is_set():
                        task2_waiting_cv.set()
                    return real_cv_wait(*a, **kw)  # type: ignore[arg-type]

                with (
                    mock.patch.object(d.asr_provider, "transcribe", side_effect=_blocking_transcribe),
                    mock.patch.object(daemon_mod, "_execute_audio_gate", side_effect=_tracking_gate),
                    mock.patch.object(d._commit_cv, "wait", side_effect=_tracking_cv_wait),
                ):
                    t1 = threading.Thread(target=d.run_utterance, args=(task1,))
                    t1.start()
                    self.assertTrue(asr_entered.wait(timeout=5.0))

                    # Enqueue task2 while task1 holds _stage1_active; task2 passes audio gate and waits on _commit_cv
                    t2 = threading.Thread(target=d.run_utterance, args=(task2,))
                    t2.start()
                    self.assertTrue(task2_past_gate.wait(timeout=5.0))
                    self.assertTrue(task2_waiting_cv.wait(timeout=5.0))

                    # OAuth login pauses auto audio while task2 is waiting on _commit_cv
                    with (
                        mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_connected),
                        mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(1, 99, 99)),
                    ):
                        d._maybe_hot_reload_oauth_refiner(allow_codex_probe=False)
                    self.assertTrue(d._codex_audio_paused_by_oauth)

                    release_asr1.set()
                    t1.join(timeout=5.0)
                    t2.join(timeout=5.0)

                # Only task1 called ASR; task2 exited immediately upon waking from _commit_cv
                self.assertEqual(len(asr_calls), 1)
                self.assertFalse(d.last_result.get("ok"))
                self.assertIn("restart", str(d.last_result.get("error") or "").lower())
            finally:
                d.close()

    def test_p1_2_asr_auto_with_explicit_refiner_codex_cli_oauth_pause_consistency(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(td_path, {"replies": ["显式精修渠道音频。"]})
            oauth_none = {
                "exists": False,
                "connected": False,
                "status": "not_configured",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": False,
                "active_profile": "",
                "account_sub": "",
            }
            oauth_connected = {
                "exists": True,
                "connected": True,
                "status": "connected",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": True,
                "active_profile": "default",
                "account_sub": "sub-p12",
            }

            class _MinPlat:
                def hud(self, *_a: object, **_kw: object) -> None:
                    pass

                def beep(self, _k: str = "error") -> None:
                    pass

                def close(self, **_kw: object) -> None:
                    pass

            cfg_auto_ref_codex = Config(
                asr=AsrConfig(provider="auto"),
                refiner=RefinerConfig(provider="codex-cli"),
            )

            # 1. Startup without OAuth lock -> selects codex-cli auto audio and enables OAuth watch
            with (
                mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_none),
                mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(0, 0, 0)),
            ):
                d = VoiceInputDaemon(cfg_auto_ref_codex, env=env, runtime_dir=rt_dir, platform=_MinPlat())
            try:
                self.assertEqual(d.asr_provider.provider_name, "codex-cli")
                self.assertTrue(d._oauth_hot_reload_enabled)
                self.assertFalse(d._codex_audio_paused_by_oauth)

                # 2. Runtime OAuth login -> status & toggle pause auto audio consistently with startup routing
                with (
                    mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_connected),
                    mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(1, 42, 42)),
                ):
                    st = d.handle_control({"cmd": "status"})
                    self.assertTrue(d._codex_audio_paused_by_oauth)
                    self.assertFalse(st["pipeline"]["asr"]["ready"])
                    self.assertIn("restart", st["pipeline"]["asr"]["reason"].lower())
                    d._last_trigger_ts = -1e9
                    tog = d.handle_control({"cmd": "toggle"})
                    self.assertFalse(tog["ok"])
                    self.assertEqual(tog["ignored"], "config_drift")
            finally:
                d.close()

            # 3. Fresh startup WITH OAuth lock -> does NOT select codex-cli auto audio (matches runtime pause)
            with (
                mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_connected),
                mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(1, 42, 42)),
            ):
                d_locked = VoiceInputDaemon(cfg_auto_ref_codex, env=env, runtime_dir=rt_dir, platform=_MinPlat())
            try:
                self.assertNotEqual(d_locked.asr_provider.provider_name, "codex-cli")
                self.assertFalse(d_locked._oauth_hot_reload_enabled)
            finally:
                d_locked.close()

            # 4. Explicit asr.provider="codex-cli" + refiner="codex-cli" remains exempt from OAuth pause
            cfg_exp = Config(
                asr=AsrConfig(provider="codex-cli"),
                refiner=RefinerConfig(provider="codex-cli"),
            )
            with (
                mock.patch("agent_voice_input.daemon.inspect_chatgpt_oauth_status", return_value=oauth_none),
                mock.patch("agent_voice_input.daemon.oauth_stat_signature", return_value=(0, 0, 0)),
            ):
                d_exp = VoiceInputDaemon(cfg_exp, env=env, runtime_dir=rt_dir, platform=_MinPlat())
            try:
                self.assertFalse(d_exp._oauth_hot_reload_enabled)
            finally:
                d_exp.close()

    def test_p1_3_sync_and_async_oversized_vs_audio_unsupported_classification(self) -> None:
        from agent_voice_input.refiner_codex_cli import _codex_error_from_turn_failed

        # Unit checks: oversized ALWAYS wins over audio-unsupported in both sync & async paths
        sync_ov = _codex_error_from_rpc_error(
            "turn/start",
            {"code": 400, "message": "Invalid input: audio payload too large"},
        )
        self.assertEqual(sync_ov.source, "config")
        self.assertFalse(sync_ov.persistent)

        sync_no_aud = _codex_error_from_rpc_error(
            "turn/start",
            {"code": 400, "message": "This model does not support audio input"},
        )
        self.assertEqual(sync_no_aud.source, "no_audio_model")
        self.assertTrue(sync_no_aud.persistent)

        async_ov = _codex_error_from_turn_failed(
            {"error": {"message": "Invalid input: audio payload too large"}},
            require_audio=True,
        )
        self.assertEqual(async_ov.source, "config")
        self.assertFalse(async_ov.persistent)

        async_no_aud = _codex_error_from_turn_failed(
            {"error": {"message": "This model does not support audio input"}},
            require_audio=True,
        )
        self.assertEqual(async_no_aud.source, "no_audio_model")
        self.assertTrue(async_no_aud.persistent)

        # End-to-end provider checks: async oversized -> retry_kind="never", 0 retries, runtime stays ready=True
        cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=2))
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            (td_path / "sync_ov").mkdir()
            _, log_s, env_s, rt_s = _setup_fake_codex(
                td_path / "sync_ov",
                {
                    "replies": ["first ok"],
                    "turn_start_rpc_errors": [
                        None,
                        {"code": 400, "message": "Invalid input: audio payload too large"},
                    ],
                },
            )
            prov_s = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_s), env=env_s, runtime_dir=rt_s)
            try:
                self.assertEqual(prov_s.transcribe(_make_wav_bytes(0.15)).text, "first ok")
                with self.assertRaises(AsrError) as cm_s:
                    prov_s.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_s.exception.retry_kind, "never")
                self.assertEqual(cm_s.exception.retries_used, 0)
                rt_s_st = prov_s.runtime_status()
                self.assertIsNotNone(rt_s_st)
                assert rt_s_st is not None
                self.assertTrue(rt_s_st.ready)
                self.assertEqual(rt_s_st.status_category, "")
                self.assertEqual(len([e for e in _read_log(log_s) if e["event"] == "turn/start"]), 2)
            finally:
                prov_s.close()

            (td_path / "async_ov").mkdir()
            _, log_ao, env_ao, rt_ao = _setup_fake_codex(
                td_path / "async_ov",
                {
                    "replies": ["first ok"],
                    "async_turn_failed_errors": [
                        None,
                        {"codexErrorInfo": "invalid_request", "message": "audio payload too large"},
                    ],
                },
            )
            prov_ao = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_ao), env=env_ao, runtime_dir=rt_ao)
            try:
                self.assertEqual(prov_ao.transcribe(_make_wav_bytes(0.15)).text, "first ok")
                with self.assertRaises(AsrError) as cm_ao:
                    prov_ao.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_ao.exception.retry_kind, "never")
                self.assertEqual(cm_ao.exception.retries_used, 0)
                rt_ao_st = prov_ao.runtime_status()
                self.assertIsNotNone(rt_ao_st)
                assert rt_ao_st is not None
                self.assertTrue(rt_ao_st.ready)
                self.assertEqual(rt_ao_st.status_category, "")
                self.assertEqual(len([e for e in _read_log(log_ao) if e["event"] == "turn/start"]), 2)
            finally:
                prov_ao.close()

            (td_path / "async_na").mkdir()
            _, log_an, env_an, rt_an = _setup_fake_codex(
                td_path / "async_na",
                {
                    "async_turn_failed_errors": [
                        {"codexErrorInfo": "invalid_request", "message": "This model does not support audio input"}
                    ]
                },
            )
            prov_an = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_an), env=env_an, runtime_dir=rt_an)
            try:
                with self.assertRaises(AsrError) as cm_an:
                    prov_an.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm_an.exception.retry_kind, "never")
                self.assertEqual(cm_an.exception.retries_used, 0)
                rt_an_st = prov_an.runtime_status()
                self.assertIsNotNone(rt_an_st)
                assert rt_an_st is not None
                self.assertFalse(rt_an_st.ready)
                self.assertEqual(rt_an_st.status_category, "no_audio_model")
                self.assertEqual(len([e for e in _read_log(log_an) if e["event"] == "turn/start"]), 1)
            finally:
                prov_an.close()

    def test_p1_4_secret_unsubscribe_error_and_timeout_discards_dirty_worker(self) -> None:
        from agent_voice_input import refiner_codex_cli as codex_mod

        cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
        ctx = AsrContext(mode="agent", session_key="codex:unsub-strict")
        secret_reply = "Bearer eyJhbGciOiJIUzI1NiJ9.unsubsecretpayload123456"

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1. JSON-RPC error on thread/unsubscribe -> dirty worker discarded, next turn spawns fresh worker
            (td_path / "err").mkdir()
            _, log_e, env_e, rt_e = _setup_fake_codex(
                td_path / "err",
                {
                    "replies": [secret_reply, "clean after worker respawn"],
                    "unsubscribe_error": {"code": -32000, "message": "internal unsubscribe error"},
                },
            )
            prov_e = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_e), env=env_e, runtime_dir=rt_e)
            try:
                prov_e.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(len(prov_e._engine._threads), 0)
                self.assertIsNone(prov_e._engine._worker)
                r2 = prov_e.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r2.text, "clean after worker respawn")
                spawns_e = [e for e in _read_log(log_e) if e["event"] == "spawn"]
                self.assertEqual(len(spawns_e), 2)
            finally:
                prov_e.close()

            # 2. Timeout on thread/unsubscribe -> dirty worker discarded, next turn spawns fresh worker
            (td_path / "hang").mkdir()
            _, log_h, env_h, rt_h = _setup_fake_codex(
                td_path / "hang",
                {
                    "replies": [secret_reply, "clean after timeout respawn"],
                    "unsubscribe_hang": True,
                },
            )
            prov_h = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_h), env=env_h, runtime_dir=rt_h)
            try:
                with mock.patch.object(codex_mod, "_CODEX_UNSUBSCRIBE_TIMEOUT_SEC", 0.08):
                    prov_h.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(len(prov_h._engine._threads), 0)
                self.assertIsNone(prov_h._engine._worker)
                r2_h = prov_h.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r2_h.text, "clean after timeout respawn")
                spawns_h = [e for e in _read_log(log_h) if e["event"] == "spawn"]
                self.assertEqual(len(spawns_h), 2)
            finally:
                prov_h.close()

            # 3. Explicit "thread not found" error -> treated as already unsubscribed, worker stays alive
            (td_path / "notfound").mkdir()
            _, log_nf, env_nf, rt_nf = _setup_fake_codex(
                td_path / "notfound",
                {
                    "replies": [secret_reply, "clean same worker"],
                    "unsubscribe_error": {"code": -32004, "message": "thread not found"},
                },
            )
            prov_nf = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_nf), env=env_nf, runtime_dir=rt_nf)
            try:
                prov_nf.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(len(prov_nf._engine._threads), 0)
                self.assertIsNotNone(prov_nf._engine._worker)
                r2_nf = prov_nf.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r2_nf.text, "clean same worker")
                spawns_nf = [e for e in _read_log(log_nf) if e["event"] == "spawn"]
                self.assertEqual(len(spawns_nf), 1)
            finally:
                prov_nf.close()

    def test_p1_5_non_final_commentary_secret_drops_audio_thread(self) -> None:
        cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
        ctx = AsrContext(mode="agent", session_key="codex:commentary-secret")

        with tempfile.TemporaryDirectory() as td:
            _, log_path, env, rt_dir = _setup_fake_codex(
                Path(td),
                {
                    "commentary_replies": [
                        "thinking: Bearer eyJhbGciOiJIUzI1NiJ9.commentarysecret1234567890",
                        "",
                    ],
                    "replies": ["干净的最终转写结果。", "第二句独立线程。"],
                },
            )
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                r1 = prov.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r1.text, "干净的最终转写结果。")
                # Commentary carried a secret -> thread slot must be dropped and unsubscribed immediately
                self.assertEqual(len(prov._engine._threads), 0)
                evs_mid = _read_log(log_path)
                self.assertTrue(
                    any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs_mid)
                )
                r2 = prov.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r2.text, "第二句独立线程。")
                turns = [e for e in _read_log(log_path) if e["event"] == "turn/start"]
                self.assertEqual([t["threadId"] for t in turns], ["thr-1", "thr-2"])
            finally:
                prov.close()

    def test_r3_p1_1_queued_utterance_detects_oauth_login_on_wakeup_without_manual_reload(self) -> None:
        from agent_voice_input import daemon as daemon_mod
        from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance
        from agent_voice_input.platform_common import ForegroundWindow

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(td_path, {"replies": ["第一句。"]})
            oauth_none = {
                "exists": False,
                "connected": False,
                "status": "not_configured",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": False,
                "active_profile": "",
                "account_sub": "",
            }
            oauth_connected = {
                "exists": True,
                "connected": True,
                "status": "connected",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": True,
                "active_profile": "default",
                "account_sub": "sub-r3-p11",
            }
            oauth_state: dict[str, object] = {"status": oauth_none, "sig": None}

            class _MinPlat:
                def hud(self, *_a: object, **_kw: object) -> None:
                    pass

                def beep(self, _k: str = "error") -> None:
                    pass

                def close(self, **_kw: object) -> None:
                    pass

            cfg = Config(asr=AsrConfig(provider="auto"), refiner=RefinerConfig(provider="auto"))
            with (
                mock.patch(
                    "agent_voice_input.daemon.inspect_chatgpt_oauth_status",
                    side_effect=lambda *_a, **_kw: oauth_state["status"],
                ),
                mock.patch(
                    "agent_voice_input.daemon.oauth_stat_signature",
                    side_effect=lambda *_a, **_kw: oauth_state["sig"],
                ),
            ):
                d = VoiceInputDaemon(cfg, env=env, runtime_dir=rt_dir, platform=_MinPlat())
                try:
                    self.assertEqual(d.asr_provider.provider_name, "codex-cli")
                    self.assertTrue(d._oauth_hot_reload_enabled)
                    self.assertIsNone(d._oauth_stat_sig)

                    wav = _make_wav_bytes(0.3)
                    asr_entered = threading.Event()
                    release_asr1 = threading.Event()
                    asr_calls: list[int] = []

                    def _blocking_transcribe(*_a: object, **_kw: object) -> AsrResult:
                        asr_calls.append(1)
                        asr_entered.set()
                        release_asr1.wait(timeout=5.0)
                        return AsrResult(
                            text="第一句。",
                            provider="codex-cli",
                            model="gpt-6.3-astra",
                            latency_ms=10,
                            is_single_hop_refined=True,
                        )

                    task2_past_gate = threading.Event()
                    real_gate = daemon_mod._execute_audio_gate

                    def _tracking_gate(*a: object, **kw: object) -> bool:
                        res = real_gate(*a, **kw)
                        if len(asr_calls) >= 1:
                            task2_past_gate.set()
                        return res

                    task1 = _QueuedUtterance(
                        seq_id=1,
                        raw_wav=wav,
                        origin_win=ForegroundWindow(title="Notes", process="Notes"),
                        no_paste=True,
                        silent_hud=False,
                        audio_source="live",
                        cancel_token=CancelToken(),
                        enqueued_ts=time.monotonic(),
                    )
                    task2 = _QueuedUtterance(
                        seq_id=2,
                        raw_wav=wav,
                        origin_win=ForegroundWindow(title="Notes", process="Notes"),
                        no_paste=True,
                        silent_hud=False,
                        audio_source="live",
                        cancel_token=CancelToken(),
                        enqueued_ts=time.monotonic(),
                    )
                    with d._lock:
                        d._pipeline_tasks.append(task1)
                        d._pipeline_tasks.append(task2)

                    task2_waiting_cv = threading.Event()
                    real_cv_wait = d._commit_cv.wait

                    def _tracking_cv_wait(*a: object, **kw: object) -> bool:
                        if task2_past_gate.is_set() and not task2_waiting_cv.is_set():
                            task2_waiting_cv.set()
                        return real_cv_wait(*a, **kw)  # type: ignore[arg-type]

                    with (
                        mock.patch.object(d.asr_provider, "transcribe", side_effect=_blocking_transcribe),
                        mock.patch.object(daemon_mod, "_execute_audio_gate", side_effect=_tracking_gate),
                        mock.patch.object(d._commit_cv, "wait", side_effect=_tracking_cv_wait),
                    ):
                        t1 = threading.Thread(target=d.run_utterance, args=(task1,))
                        t1.start()
                        self.assertTrue(asr_entered.wait(timeout=5.0))

                        t2 = threading.Thread(target=d.run_utterance, args=(task2,))
                        t2.start()
                        self.assertTrue(task2_past_gate.wait(timeout=5.0))
                        self.assertTrue(task2_waiting_cv.wait(timeout=5.0))

                        # Mutate OAuth state externally WITHOUT calling _maybe_hot_reload_oauth_refiner/status/toggle
                        oauth_state["status"] = oauth_connected
                        oauth_state["sig"] = (1, 777, 777)
                        self.assertFalse(d._codex_audio_paused_by_oauth)

                        release_asr1.set()
                        t1.join(timeout=5.0)
                        t2.join(timeout=5.0)

                    # Task 2 must observe the OAuth login upon acquiring Stage 1, pause, and NOT send audio
                    self.assertEqual(len(asr_calls), 1)
                    self.assertTrue(d._codex_audio_paused_by_oauth)
                    self.assertFalse(d._stage1_active)
                    self.assertFalse(d.last_result.get("ok"))
                    self.assertIn("restart", str(d.last_result.get("error") or "").lower())
                finally:
                    d.close()

    def test_r3_p1_2_startup_missing_oauth_file_none_sig_not_overwritten_during_login_race(self) -> None:
        from agent_voice_input import daemon as daemon_mod
        from agent_voice_input.daemon import VoiceInputDaemon, _OAUTH_SIG_NEEDS_CONVERGE

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(td_path, {"replies": ["启动竞态音频。"]})
            oauth_none = {
                "exists": False,
                "connected": False,
                "status": "not_configured",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": False,
                "active_profile": "",
                "account_sub": "",
            }
            oauth_connected = {
                "exists": True,
                "connected": True,
                "status": "connected",
                "permissions_ok": True,
                "storage_error": "",
                "has_required_scope": True,
                "active_profile": "default",
                "account_sub": "sub-r3-p12",
            }
            oauth_state: dict[str, object] = {"status": oauth_none, "sig": None}
            real_resolve_pipe = daemon_mod.resolve_pipeline_snapshot

            def _racing_resolve_pipeline(*a: object, **kw: object) -> object:
                res = real_resolve_pipe(*a, **kw)  # type: ignore[arg-type]
                # Simulate user completing `auth login` during Codex CLI login probe in startup
                oauth_state["status"] = oauth_connected
                oauth_state["sig"] = (1, 555, 555)
                return res

            class _MinPlat:
                def hud(self, *_a: object, **_kw: object) -> None:
                    pass

                def beep(self, _k: str = "error") -> None:
                    pass

                def close(self, **_kw: object) -> None:
                    pass

            cfg = Config(asr=AsrConfig(provider="auto"), refiner=RefinerConfig(provider="codex-cli"))
            with (
                mock.patch(
                    "agent_voice_input.daemon.inspect_chatgpt_oauth_status",
                    side_effect=lambda *_a, **_kw: oauth_state["status"],
                ),
                mock.patch(
                    "agent_voice_input.daemon.oauth_stat_signature",
                    side_effect=lambda *_a, **_kw: oauth_state["sig"],
                ),
                mock.patch(
                    "agent_voice_input.daemon.resolve_pipeline_snapshot",
                    side_effect=_racing_resolve_pipeline,
                ),
            ):
                d = VoiceInputDaemon(cfg, env=env, runtime_dir=rt_dir, platform=_MinPlat())
                try:
                    self.assertEqual(d.asr_provider.provider_name, "codex-cli")
                    self.assertTrue(d._oauth_hot_reload_enabled)
                    # Captured None baseline MUST NOT be overwritten with the post-login (1, 555, 555) sig
                    self.assertIsNone(d._oauth_stat_sig)
                    self.assertFalse(d._codex_audio_paused_by_oauth)

                    # Next status/hot-reload sees (1, 555, 555) != None and pauses immediately
                    st = d.handle_control({"cmd": "status"})
                    self.assertTrue(d._codex_audio_paused_by_oauth)
                    self.assertFalse(st["pipeline"]["asr"]["ready"])
                    self.assertIn("restart", st["pipeline"]["asr"]["reason"].lower())
                finally:
                    d.close()

            # Uncaptured baseline (injected refiner -> _owns_refiner=False) MUST fall back to _OAUTH_SIG_NEEDS_CONVERGE
            oauth_state["status"] = oauth_none
            oauth_state["sig"] = None
            with (
                mock.patch(
                    "agent_voice_input.daemon.inspect_chatgpt_oauth_status",
                    side_effect=lambda *_a, **_kw: oauth_state["status"],
                ),
                mock.patch(
                    "agent_voice_input.daemon.oauth_stat_signature",
                    side_effect=lambda *_a, **_kw: oauth_state["sig"],
                ),
            ):
                d_ext = VoiceInputDaemon(
                    cfg,
                    refiner=NoopRefiner(),
                    env=env,
                    runtime_dir=rt_dir,
                    platform=_MinPlat(),
                )
                try:
                    self.assertTrue(d_ext._oauth_hot_reload_enabled)
                    self.assertIs(d_ext._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)
                    oauth_state["status"] = oauth_connected
                    oauth_state["sig"] = (1, 666, 666)
                    d_ext._maybe_hot_reload_oauth_refiner(allow_codex_probe=False)
                    self.assertTrue(d_ext._codex_audio_paused_by_oauth)
                finally:
                    d_ext.close()

    def test_r3_p1_3_structured_http_413_and_400_prioritized_over_connection_transient(self) -> None:
        from agent_voice_input.refiner_codex_cli import _codex_error_from_turn_failed

        # 1. Async structured httpConnectionFailed + HTTP 413 / 400
        a413 = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 413}},
                    "message": "audio payload too large",
                }
            },
            require_audio=True,
        )
        self.assertEqual(a413.source, "config")
        self.assertFalse(a413.persistent)

        a413_bare = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 413}},
                    "message": "HTTP 413",
                }
            },
            require_audio=True,
        )
        self.assertEqual(a413_bare.source, "config")
        self.assertFalse(a413_bare.persistent)

        a400_no_aud = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                    "message": "This model does not support audio input",
                }
            },
            require_audio=True,
        )
        self.assertEqual(a400_no_aud.source, "no_audio_model")
        self.assertTrue(a400_no_aud.persistent)

        a400_text_only = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                    "message": "This model does not support audio input",
                }
            },
            require_audio=False,
        )
        self.assertEqual(a400_text_only.source, "status")
        self.assertFalse(a400_text_only.persistent)

        a400_ov = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                    "message": "Invalid input: audio payload too large",
                }
            },
            require_audio=True,
        )
        self.assertEqual(a400_ov.source, "config")
        self.assertFalse(a400_ov.persistent)

        # 2. Sync structured httpConnectionFailed + HTTP 413 / 400 (both direct data and nested codexErrorInfo)
        s413 = _codex_error_from_rpc_error(
            "turn/start",
            {
                "code": -32000,
                "data": {"httpConnectionFailed": {"httpStatusCode": 413}},
                "message": "audio payload too large",
            },
        )
        self.assertEqual(s413.source, "config")
        self.assertFalse(s413.persistent)

        s413_nested = _codex_error_from_rpc_error(
            "turn/start",
            {
                "code": -32000,
                "data": {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 413}}},
                "message": "HTTP 413",
            },
        )
        self.assertEqual(s413_nested.source, "config")
        self.assertFalse(s413_nested.persistent)

        s400_no_aud = _codex_error_from_rpc_error(
            "turn/start",
            {
                "code": -32000,
                "data": {"httpConnectionFailed": {"httpStatusCode": 400}},
                "message": "This model does not support audio input",
            },
        )
        self.assertEqual(s400_no_aud.source, "no_audio_model")
        self.assertTrue(s400_no_aud.persistent)

        # Priority preserved for 401 / 429 / 5xx even with audio/oversized text
        s503 = _codex_error_from_rpc_error(
            "turn/start",
            {
                "code": -32000,
                "data": {"httpConnectionFailed": {"httpStatusCode": 503}},
                "message": "audio payload too large",
            },
        )
        self.assertEqual(s503.source, "status")
        self.assertFalse(s503.persistent)

        # 3. End-to-end provider checks with max_retries=2 -> 0 retries and exact runtime status
        cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=2))
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # Async 413 wrapped in httpConnectionFailed -> 0 retries, runtime stays ready=True
            (td_path / "a413").mkdir()
            _, log_a413, env_a413, rt_a413 = _setup_fake_codex(
                td_path / "a413",
                {
                    "replies": ["ok"],
                    "async_turn_failed_errors": [
                        None,
                        {
                            "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 413}},
                            "message": "audio payload too large",
                        },
                    ],
                },
            )
            prov_a413 = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_a413), env=env_a413, runtime_dir=rt_a413)
            try:
                self.assertEqual(prov_a413.transcribe(_make_wav_bytes(0.15)).text, "ok")
                with self.assertRaises(AsrError) as cm:
                    prov_a413.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm.exception.retry_kind, "never")
                self.assertEqual(cm.exception.retries_used, 0)
                st_a413 = prov_a413.runtime_status()
                assert st_a413 is not None
                self.assertTrue(st_a413.ready)
                self.assertEqual(st_a413.status_category, "")
                self.assertEqual(len([e for e in _read_log(log_a413) if e["event"] == "turn/start"]), 2)
            finally:
                prov_a413.close()

            # Async 400 wrapped in httpConnectionFailed (no audio) -> 0 retries, persists no_audio_model
            (td_path / "a400").mkdir()
            _, log_a400, env_a400, rt_a400 = _setup_fake_codex(
                td_path / "a400",
                {
                    "async_turn_failed_errors": [
                        {
                            "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                            "message": "This model does not support audio input",
                        }
                    ]
                },
            )
            prov_a400 = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_a400), env=env_a400, runtime_dir=rt_a400)
            try:
                with self.assertRaises(AsrError) as cm:
                    prov_a400.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm.exception.retry_kind, "never")
                self.assertEqual(cm.exception.retries_used, 0)
                st_a400 = prov_a400.runtime_status()
                assert st_a400 is not None
                self.assertFalse(st_a400.ready)
                self.assertEqual(st_a400.status_category, "no_audio_model")
                self.assertEqual(len([e for e in _read_log(log_a400) if e["event"] == "turn/start"]), 1)
            finally:
                prov_a400.close()

            # Sync 413 & 400 wrapped in httpConnectionFailed -> 0 retries, exact persistence
            (td_path / "s413").mkdir()
            _, log_s413, env_s413, rt_s413 = _setup_fake_codex(
                td_path / "s413",
                {
                    "replies": ["ok"],
                    "turn_start_rpc_errors": [
                        None,
                        {
                            "code": -32000,
                            "data": {"httpConnectionFailed": {"httpStatusCode": 413}},
                            "message": "audio payload too large",
                        },
                    ],
                },
            )
            prov_s413 = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_s413), env=env_s413, runtime_dir=rt_s413)
            try:
                self.assertEqual(prov_s413.transcribe(_make_wav_bytes(0.15)).text, "ok")
                with self.assertRaises(AsrError) as cm:
                    prov_s413.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm.exception.retry_kind, "never")
                self.assertEqual(cm.exception.retries_used, 0)
                st_s413 = prov_s413.runtime_status()
                assert st_s413 is not None
                self.assertTrue(st_s413.ready)
                self.assertEqual(len([e for e in _read_log(log_s413) if e["event"] == "turn/start"]), 2)
            finally:
                prov_s413.close()

            (td_path / "s400").mkdir()
            _, log_s400, env_s400, rt_s400 = _setup_fake_codex(
                td_path / "s400",
                {
                    "turn_start_rpc_errors": [
                        {
                            "code": -32000,
                            "data": {"httpConnectionFailed": {"httpStatusCode": 400}},
                            "message": "This model does not support audio input",
                        }
                    ]
                },
            )
            prov_s400 = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_s400), env=env_s400, runtime_dir=rt_s400)
            try:
                with self.assertRaises(AsrError) as cm:
                    prov_s400.transcribe(_make_wav_bytes(0.15))
                self.assertEqual(cm.exception.retry_kind, "never")
                self.assertEqual(cm.exception.retries_used, 0)
                st_s400 = prov_s400.runtime_status()
                assert st_s400 is not None
                self.assertFalse(st_s400.ready)
                self.assertEqual(st_s400.status_category, "no_audio_model")
                self.assertEqual(len([e for e in _read_log(log_s400) if e["event"] == "turn/start"]), 1)
            finally:
                prov_s400.close()

    def test_r3_p1_4_secret_cancel_and_deferred_unsubscribe_failure_discard_dirty_worker(self) -> None:
        from agent_voice_input import refiner_codex_cli as codex_mod

        cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
        ctx = AsrContext(mode="agent", session_key="codex:r3-p14")
        secret_commentary = "thinking: Bearer eyJhbGciOiJIUzI1NiJ9.r3p14secretpayload123456"

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # (A1) Graceful interrupt after secret commentary + unsubscribe error -> MUST discard dirty worker
            (td_path / "a1").mkdir()
            _, log_a1, env_a1, rt_a1 = _setup_fake_codex(
                td_path / "a1",
                {
                    "commentary_replies": [secret_commentary, ""],
                    "wait_for_interrupt_on_turn": 1,
                    "unsubscribe_error": {"code": -32000, "message": "unsubscribe failed"},
                    "replies": ["unused", "fresh worker reply"],
                },
            )
            prov_a1 = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_a1), env=env_a1, runtime_dir=rt_a1)
            try:
                tok_a1 = CancelToken()
                out_a1: list[AsrResult] = []

                def _run_a1() -> None:
                    out_a1.append(prov_a1.transcribe(_make_wav_bytes(0.15), context=ctx, cancel_token=tok_a1))

                th_a1 = threading.Thread(target=_run_a1)
                th_a1.start()
                dl_a1 = time.monotonic() + 5.0
                while time.monotonic() < dl_a1:
                    if any(e.get("event") == "commentary_sent" for e in _read_log_polling(log_a1)):
                        break
                    time.sleep(0.01)
                # Give worker reader loop a brief beat to process the commentary item before cancel
                time.sleep(0.05)
                tok_a1.cancel("cancelled")
                th_a1.join(timeout=5.0)
                self.assertEqual(len(out_a1), 1)
                self.assertEqual(out_a1[0].text, "")
                self.assertIsNone(prov_a1._engine._worker)

                r_a1_next = prov_a1.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r_a1_next.text, "fresh worker reply")
                self.assertEqual(len([e for e in _read_log(log_a1) if e["event"] == "spawn"]), 2)
            finally:
                prov_a1.close()

            # (A1-control) Graceful interrupt after secret commentary + unsubscribe OK -> worker preserved
            (td_path / "a1_ok").mkdir()
            _, log_a1o, env_a1o, rt_a1o = _setup_fake_codex(
                td_path / "a1_ok",
                {
                    "commentary_replies": [secret_commentary, ""],
                    "wait_for_interrupt_on_turn": 1,
                    "replies": ["unused", "same worker reply"],
                },
            )
            prov_a1o = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_a1o), env=env_a1o, runtime_dir=rt_a1o)
            try:
                tok_a1o = CancelToken()
                th_a1o = threading.Thread(
                    target=lambda: prov_a1o.transcribe(_make_wav_bytes(0.15), context=ctx, cancel_token=tok_a1o)
                )
                th_a1o.start()
                dl_a1o = time.monotonic() + 5.0
                while time.monotonic() < dl_a1o:
                    if any(e.get("event") == "commentary_sent" for e in _read_log_polling(log_a1o)):
                        break
                    time.sleep(0.01)
                time.sleep(0.05)
                tok_a1o.cancel("cancelled")
                th_a1o.join(timeout=5.0)
                self.assertIsNotNone(prov_a1o._engine._worker)
                r_a1o_next = prov_a1o.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r_a1o_next.text, "same worker reply")
                self.assertEqual(len([e for e in _read_log(log_a1o) if e["event"] == "spawn"]), 1)
            finally:
                prov_a1o.close()

            # (A2) Direct turn/completed(status="interrupted") after secret commentary + unsubscribe error -> discard worker
            (td_path / "a2").mkdir()
            _, log_a2, env_a2, rt_a2 = _setup_fake_codex(
                td_path / "a2",
                {
                    "commentary_replies": [secret_commentary, ""],
                    "emit_interrupted_on_turn": 1,
                    "unsubscribe_error": {"code": -32000, "message": "unsubscribe failed"},
                    "replies": ["unused", "fresh after direct interrupt"],
                },
            )
            prov_a2 = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_a2), env=env_a2, runtime_dir=rt_a2)
            try:
                # Cancel becomes True right when turn/completed(interrupted) is evaluated (after turn/start)
                cancelled_a2 = False
                orig_select = codex_mod._codex_scope_status

                def _cancel_on_interrupted(
                    msg: object, *, active_thread_id: str, active_turn_id: str
                ) -> str:
                    nonlocal cancelled_a2
                    if isinstance(msg, dict) and msg.get("method") == "turn/completed":
                        cancelled_a2 = True
                    return orig_select(
                        msg,  # type: ignore[arg-type]
                        active_thread_id=active_thread_id,
                        active_turn_id=active_turn_id,
                    )

                with mock.patch.object(codex_mod, "_codex_scope_status", side_effect=_cancel_on_interrupted):
                    res_a2 = prov_a2.transcribe(
                        _make_wav_bytes(0.15),
                        context=ctx,
                        is_cancelled=lambda: cancelled_a2,
                    )
                self.assertEqual(res_a2.text, "")
                self.assertIsNone(prov_a2._engine._worker)
                r_a2_next = prov_a2.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r_a2_next.text, "fresh after direct interrupt")
                self.assertEqual(len([e for e in _read_log(log_a2) if e["event"] == "spawn"]), 2)
            finally:
                prov_a2.close()

            # (B1) Deferred secret unsubscribe queued during concurrent worker lock contention, drained at _finish_worker_busy
            (td_path / "b1").mkdir()
            gate_b1 = td_path / "b1" / "release.flag"
            _, log_b1, env_b1, rt_b1 = _setup_fake_codex(
                td_path / "b1",
                {
                    "replies": ["seed thread", "concurrent selftest", "after respawn"],
                    "turn_gate_file": str(gate_b1),
                    "turn_gate_file_on_turn": 2,
                    "unsubscribe_error": {"code": -32000, "message": "deferred unsub failed"},
                },
            )
            prov_b1 = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_b1), env=env_b1, runtime_dir=rt_b1)
            try:
                self.assertEqual(prov_b1.transcribe(_make_wav_bytes(0.15), context=ctx).text, "seed thread")
                self.assertEqual(len(prov_b1._engine._threads), 1)

                # Start concurrent stateless call (like selftest_wav) holding _worker_lock
                th_b1 = threading.Thread(
                    target=lambda: prov_b1.transcribe(
                        _make_wav_bytes(0.15),
                        context=AsrContext(mode="agent", isolate_session=True),
                    )
                )
                th_b1.start()
                dl_b1 = time.monotonic() + 5.0
                while time.monotonic() < dl_b1:
                    if any(e.get("event") == "turn_waiting_gate" for e in _read_log_polling(log_b1)):
                        break
                    time.sleep(0.01)

                # drop_audio_thread times out waiting for _worker_lock -> queues (epoch, tid, is_secret=True)
                with mock.patch.object(codex_mod, "_CODEX_UNSUBSCRIBE_TIMEOUT_SEC", 0.04):
                    self.assertTrue(prov_b1.drop_audio_thread(ctx))
                self.assertEqual(len(prov_b1._engine._threads), 0)
                with prov_b1._engine._threads_lock:
                    self.assertEqual(len(prov_b1._engine._pending_unsubscribes), 1)
                    self.assertTrue(prov_b1._engine._pending_unsubscribes[0][2])

                # Release concurrent call -> _finish_worker_busy drains secret unsub, sees error, discards dirty worker
                gate_b1.write_text("go", encoding="utf-8")
                th_b1.join(timeout=5.0)
                self.assertIsNone(prov_b1._engine._worker)
                with prov_b1._engine._threads_lock:
                    self.assertEqual(len(prov_b1._engine._pending_unsubscribes), 0)

                r_b1_next = prov_b1.transcribe(_make_wav_bytes(0.15), context=ctx)
                self.assertEqual(r_b1_next.text, "after respawn")
                self.assertEqual(len([e for e in _read_log(log_b1) if e["event"] == "spawn"]), 2)
            finally:
                prov_b1.close()

            # (B2) Deferred secret unsubscribe drained on reused worker start (_run_app_server_session) + LRU best-effort control
            (td_path / "b2").mkdir()
            _, log_b2, env_b2, rt_b2 = _setup_fake_codex(
                td_path / "b2",
                {
                    "replies": ["seed", "after lru fail", "after secret fail respawn"],
                    "unsubscribe_error": {"code": -32000, "message": "unsub failed"},
                },
            )
            prov_b2 = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env_b2), env=env_b2, runtime_dir=rt_b2)
            try:
                self.assertEqual(prov_b2.transcribe(_make_wav_bytes(0.15), context=ctx).text, "seed")
                assert prov_b2._engine._worker is not None
                ep1 = prov_b2._engine._worker.epoch

                # Ordinary LRU eviction (is_secret=False) failure stays best-effort -> worker preserved
                with prov_b2._engine._threads_lock:
                    prov_b2._engine._pending_unsubscribes.append((ep1, "thr-lru-old", False))
                self.assertEqual(prov_b2.transcribe(_make_wav_bytes(0.15), context=ctx).text, "after lru fail")
                self.assertEqual(len([e for e in _read_log(log_b2) if e["event"] == "spawn"]), 1)

                # Deferred secret eviction (is_secret=True) failure on reused worker -> discards dirty worker & respawns cleanly
                with prov_b2._engine._worker_lock:
                    with mock.patch.object(codex_mod, "_CODEX_UNSUBSCRIBE_TIMEOUT_SEC", 0.03):
                        # Run drop_audio_thread from another thread while _worker_lock is held
                        dropped_box: list[bool] = []
                        t_drop = threading.Thread(
                            target=lambda: dropped_box.append(
                                prov_b2.drop_audio_thread(ctx)
                            )
                        )
                        t_drop.start()
                        t_drop.join(timeout=5.0)
                        self.assertEqual(dropped_box, [True])

                self.assertEqual(
                    prov_b2.transcribe(_make_wav_bytes(0.15), context=ctx).text,
                    "after secret fail respawn",
                )
                self.assertEqual(len([e for e in _read_log(log_b2) if e["event"] == "spawn"]), 2)
            finally:
                prov_b2.close()


class TestCodexCliDoctorHints(unittest.TestCase):
    """Verify stage-aware doctor --ping hints, real audio model error alignment, and Windows Store guidance."""

    def test_real_audio_model_selector_errors_align_hud_and_doctor(self) -> None:
        from agent_voice_input import _os_compat, cli_doctor, hud, refiner_codex_cli as codex_mod

        cfg = Config(asr=AsrConfig(provider="codex-cli"), refiner=RefinerConfig(provider="off"))
        env = {"HOME": "/nonexistent-test-home"}
        text_only = codex_mod._CodexModelInfo(
            model="gpt-6.1-terra",
            id="gpt-6.1-terra",
            default_effort="low",
            supported_efforts=("low",),
            input_modalities=("text",),
        )
        audio_a = codex_mod._CodexModelInfo(
            model="audio-alpha",
            id="audio-alpha",
            default_effort="low",
            supported_efforts=("low",),
            input_modalities=("text", "audio"),
        )
        audio_b = codex_mod._CodexModelInfo(
            model="audio-beta",
            id="audio-beta",
            default_effort="low",
            supported_efforts=("low",),
            input_modalities=("text", "audio"),
        )

        # Generate all 4 real errors from select_audio_model_from_catalog + runtime rejected audio input
        _, _, err_unknown = codex_mod.select_audio_model_from_catalog(
            (text_only, audio_a), "expired-audio-99", model_explicit=True
        )
        _, _, err_text_only = codex_mod.select_audio_model_from_catalog(
            (text_only, audio_a), "gpt-6.1-terra", model_explicit=True
        )
        _, _, err_no_audio = codex_mod.select_audio_model_from_catalog(
            (text_only,), "", model_explicit=False
        )
        _, _, err_ambiguous = codex_mod.select_audio_model_from_catalog(
            (audio_a, audio_b), "", model_explicit=False, preferred_models=()
        )
        rejected_rpc = codex_mod._codex_classify_oversized_or_audio_unsupported(
            "this model does not support audio modality",
            label=" (invalid_request)",
            allow_audio_unsupported=True,
        )
        assert rejected_rpc is not None
        err_rejected = str(rejected_rpc)
        with self.assertRaises(codex_mod._CodexCliRpcError) as effort_ctx:
            codex_mod._codex_select_model_and_effort(
                (audio_a,),
                "",
                model_explicit=False,
                requested_effort="high",
                effort_explicit=True,
                require_audio=True,
            )
        err_effort = str(effort_ctx.exception)
        self.assertIn("does not accept effort", err_effort)

        # 1. All 6 real audio model/effort errors classify as 'model' in HUD (raw and wrapped in FAIL(...))
        for raw_err in (err_unknown, err_text_only, err_no_audio, err_ambiguous, err_rejected, err_effort):
            for sample in (raw_err, f"FAIL (120ms: {raw_err})"):
                with self.subTest(hud_sample=sample):
                    self.assertEqual(hud._classify_upstream_error(sample), "model")
                    self.assertEqual(
                        hud.format_asr_error_hud_text(sample, lang="zh"), "✕ 语音模型不可用"
                    )
                    self.assertEqual(
                        hud.format_asr_error_hud_text(sample, lang="en"), "✕ ASR model unavailable"
                    )

        # 2. doctor _ping_failure_fix_hint gives accurate [asr] guidance for each real error
        with mock.patch.object(_os_compat, "is_windows", return_value=False):
            hint_unknown = cli_doctor._ping_failure_fix_hint(
                f"FAIL (80ms: {err_unknown})", provider="codex-cli", env=env, cfg=cfg, stage="asr"
            )
            hint_text_only = cli_doctor._ping_failure_fix_hint(
                f"FAIL (80ms: {err_text_only})", provider="codex-cli", env=env, cfg=cfg, stage="asr"
            )
            hint_no_audio = cli_doctor._ping_failure_fix_hint(
                f"FAIL (80ms: {err_no_audio})", provider="codex-cli", env=env, cfg=cfg, stage="asr"
            )
            hint_ambiguous = cli_doctor._ping_failure_fix_hint(
                f"FAIL (80ms: {err_ambiguous})", provider="codex-cli", env=env, cfg=cfg, stage="asr"
            )
            hint_rejected = cli_doctor._ping_failure_fix_hint(
                f"FAIL (80ms: {err_rejected})", provider="codex-cli", env=env, cfg=cfg, stage="asr"
            )
            hint_effort = cli_doctor._ping_failure_fix_hint(
                f"FAIL (80ms: {err_effort})", provider="codex-cli", env=env, cfg=cfg, stage="asr"
            )

        for label, hint in (
            ("unknown", hint_unknown),
            ("text_only", hint_text_only),
            ("no_audio", hint_no_audio),
            ("ambiguous", hint_ambiguous),
            ("rejected", hint_rejected),
            ("effort", hint_effort),
        ):
            self.assertIsNotNone(hint, label)
            assert hint is not None
            self.assertIn("[asr]", hint, label)
            self.assertNotIn("agent-voice-input auth login", hint, label)
            self.assertNotIn("refiner.provider", hint, label)

        assert (
            hint_unknown
            and hint_text_only
            and hint_no_audio
            and hint_ambiguous
            and hint_rejected
            and hint_effort
        )
        self.assertIn("[asr].model", hint_unknown)
        self.assertIn("unset [asr].model", hint_unknown)
        self.assertIn("[asr].model", hint_text_only)
        self.assertIn("unset [asr].model", hint_text_only)
        self.assertIn("audio-capable", hint_no_audio)
        self.assertIn('provider = "codex-cli"', err_ambiguous)
        self.assertIn('model = "<audio-model>"', err_ambiguous)
        self.assertIn('provider = "codex-cli"', hint_ambiguous)
        self.assertIn('model = "<audio-model>"', hint_ambiguous)
        self.assertNotIn("unset [asr].model", hint_ambiguous)
        self.assertIn("audio-capable", hint_rejected)
        self.assertIn("[asr].effort", hint_effort)
        self.assertIn("unset [asr].effort", hint_effort)
        self.assertNotIn("codex login status", hint_effort)
        self.assertNotIn("chatgpt.com/settings/usage", hint_effort)

        # 3. End-to-end `doctor --ping --json` via real _doctor_run_pings surfaces the [asr].effort fix
        from contextlib import redirect_stdout

        cfg_eff = Config(
            asr=AsrConfig(provider="codex-cli", effort="high"),
            refiner=RefinerConfig(provider="off"),
        )
        with tempfile.TemporaryDirectory() as td:
            doc_env = {"HOME": td}
            st_eff = cli_doctor._DoctorState(
                cfg=cfg_eff,
                env=doc_env,
                creds=resolve_credentials(cfg_eff, doc_env),
                rt_dir=Path(td),
                as_json=True,
                all_secrets=(),
                platform_kind="linux",
                asr_ready=True,
                eff_asr="codex-cli",
                eff_asr_model="audio-alpha",
                ref_ping_needed=False,
            )
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=False),
                mock.patch.object(
                    codex_mod, "inspect_codex_bin", return_value=("/usr/local/bin/codex", "")
                ),
                mock.patch.object(
                    codex_mod.CodexCliRefiner,
                    "_ensure_empty_workdir",
                    return_value=Path(td),
                ),
                mock.patch.object(
                    codex_mod.CodexCliRefiner,
                    "_run_app_server_session",
                    side_effect=codex_mod._CodexCliRpcError(err_effort, source="config"),
                ),
            ):
                cli_doctor._doctor_run_pings(st_eff, ping=True, remote_ping=False, transport=None)
                buf_eff = io.StringIO()
                with redirect_stdout(buf_eff):
                    cli_doctor._doctor_emit_json_report(st_eff, include_ping=True)
            rep_eff = json.loads(buf_eff.getvalue())
        self.assertEqual(rep_eff["ping"]["asr"]["status"], "FAIL")
        self.assertIn("does not accept effort", rep_eff["ping"]["asr"]["detail"])
        joined_eff_fixes = "\n".join(rep_eff.get("fixes") or [])
        self.assertIn("[asr].effort", joined_eff_fixes)
        self.assertIn("unset [asr].effort", joined_eff_fixes)
        self.assertNotIn("codex login status", joined_eff_fixes)
        self.assertNotIn("chatgpt.com/settings/usage", joined_eff_fixes)

    def test_zero_key_auto_asr_ambiguous_audio_model_guidance_preserves_codex_cli_routing(self) -> None:
        """R2 P1-2: zero-key asr.provider=auto requires setting BOTH provider='codex-cli' and model."""
        from agent_voice_input import _os_compat, cli_doctor, config as cfg_mod, refiner_codex_cli as codex_mod

        codex_ready_status = {"state": "chatgpt", "bin": "/usr/local/bin/codex", "reason": "ok"}
        oauth_none = {"has_file": False, "valid": False, "state": "missing"}
        env = {"HOME": "/nonexistent-test-home"}
        creds = resolve_credentials(Config(), env)

        # 1. Zero-key asr.provider="auto" with empty model auto-selects codex-cli
        cfg_auto = Config(asr=AsrConfig(provider="auto", model=""), refiner=RefinerConfig(provider="auto"))
        self.assertEqual(
            cfg_mod.select_asr_provider(
                cfg_auto, creds, env=env, oauth_status=oauth_none, codex_cli_status=codex_ready_status
            ),
            "codex-cli",
        )

        # 2. Setting ONLY asr.model under provider="auto" falls back to dashscope (why both fields are required)
        cfg_model_only = Config(
            asr=AsrConfig(provider="auto", model="audio-alpha"), refiner=RefinerConfig(provider="auto")
        )
        self.assertEqual(
            cfg_mod.select_asr_provider(
                cfg_model_only, creds, env=env, oauth_status=oauth_none, codex_cli_status=codex_ready_status
            ),
            "dashscope",
        )

        # 3. Following the updated hint (provider="codex-cli" + model="audio-alpha") stays on codex-cli
        cfg_explicit = Config(
            asr=AsrConfig(provider="codex-cli", model="audio-alpha"), refiner=RefinerConfig(provider="auto")
        )
        self.assertEqual(
            cfg_mod.select_asr_provider(
                cfg_explicit, creds, env=env, oauth_status=oauth_none, codex_cli_status=codex_ready_status
            ),
            "codex-cli",
        )

        # 4. Both upstream error and doctor Fix hint spell out setting provider="codex-cli" and model
        #    AND survive the real 160-char truncation in CodexCliAudioProvider.probe_ping -> doctor --ping.
        from contextlib import redirect_stdout

        audio_a = codex_mod._CodexModelInfo(
            model="audio-alpha-preview-2026",
            id="audio-alpha-preview-2026",
            default_effort="low",
            supported_efforts=("low",),
            input_modalities=("text", "audio"),
        )
        audio_b = codex_mod._CodexModelInfo(
            model="audio-beta-preview-2026",
            id="audio-beta-preview-2026",
            default_effort="low",
            supported_efforts=("low",),
            input_modalities=("text", "audio"),
        )
        chosen, err_src, err_msg = codex_mod.select_audio_model_from_catalog(
            (audio_a, audio_b), "", model_explicit=False, preferred_models=()
        )
        self.assertIsNone(chosen)
        self.assertEqual(err_src, "config")
        self.assertGreater(len(err_msg), 160)
        self.assertIn('[asr] provider = "codex-cli"', err_msg)
        self.assertIn('model = "<audio-model>"', err_msg)
        with tempfile.TemporaryDirectory() as td:
            doc_env = {"HOME": td}
            st = cli_doctor._DoctorState(
                cfg=cfg_auto,
                env=doc_env,
                creds=creds,
                rt_dir=Path(td),
                as_json=True,
                all_secrets=(),
                platform_kind="linux",
                asr_ready=True,
                eff_asr="codex-cli",
                eff_asr_model="",
                ref_ping_needed=False,
            )
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=False),
                mock.patch.object(
                    codex_mod, "inspect_codex_bin", return_value=("/usr/local/bin/codex", "")
                ),
                mock.patch.object(
                    codex_mod.CodexCliRefiner,
                    "_ensure_empty_workdir",
                    return_value=Path(td),
                ),
                mock.patch.object(
                    codex_mod.CodexCliRefiner,
                    "_run_app_server_session",
                    side_effect=codex_mod._CodexCliRpcError(err_msg, source=err_src),
                ),
            ):
                cli_doctor._doctor_run_pings(st, ping=True, remote_ping=False, transport=None)
                json_buf = io.StringIO()
                with redirect_stdout(json_buf):
                    cli_doctor._doctor_emit_json_report(st, include_ping=True)

            report = json.loads(json_buf.getvalue())
            self.assertEqual(report["ping"]["asr"]["status"], "FAIL")
            ping_detail = report["ping"]["asr"]["detail"]
            self.assertIn('[asr] provider = "codex-cli"', ping_detail)
            self.assertIn('model = "<audio-model>"', ping_detail)
            joined_fixes = "\n".join(report["fixes"])
            self.assertIn('provider = "codex-cli"', joined_fixes)
            self.assertIn('model = "<audio-model>"', joined_fixes)
            self.assertIn("[asr]", joined_fixes)

    def test_doctor_ping_single_hop_asr_detail_and_fixes_never_leak_refiner_advice(self) -> None:
        """P1-4 regression: doctor --ping for asr.provider=codex-cli keeps text, JSON detail, and fixes stage-pure."""
        from contextlib import redirect_stdout
        from agent_voice_input import (
            _os_compat,
            cli_doctor,
            cli_ping,
            refiner_codex_cli as codex_mod,
        )

        cfg = Config(asr=AsrConfig(provider="codex-cli"), refiner=RefinerConfig(provider="off"))
        creds = resolve_credentials(cfg, {})

        # Real audio-stage handshake errors vs refiner-stage handshake errors
        with self.assertRaises(codex_mod._CodexCliRpcError) as cm_base_asr:
            codex_mod._codex_validate_config_and_collect_mcp(
                {"config": {"openai_base_url": "https://proxy.example/v1"}},
                require_audio=True,
            )
        with self.assertRaises(codex_mod._CodexCliRpcError) as cm_base_ref:
            codex_mod._codex_validate_config_and_collect_mcp(
                {"config": {"openai_base_url": "https://proxy.example/v1"}},
                require_audio=False,
            )
        self.assertIn("refiner.provider='openai'", str(cm_base_ref.exception))
        self.assertNotIn("refiner.provider", str(cm_base_asr.exception))

        with self.assertRaises(codex_mod._CodexCliRpcError) as cm_nologin_asr:
            codex_mod._codex_parse_account({"account": None}, require_audio=True)
        with self.assertRaises(codex_mod._CodexCliRpcError) as cm_nologin_ref:
            codex_mod._codex_parse_account({"account": None}, require_audio=False)
        self.assertIn("agent-voice-input auth login", str(cm_nologin_ref.exception))
        self.assertNotIn("agent-voice-input auth login", str(cm_nologin_asr.exception))

        with self.assertRaises(codex_mod._CodexCliRpcError) as cm_apikey_asr:
            codex_mod._codex_parse_account({"account": {"type": "apiKey"}}, require_audio=True)
        with self.assertRaises(codex_mod._CodexCliRpcError) as cm_apikey_ref:
            codex_mod._codex_parse_account({"account": {"type": "apiKey"}}, require_audio=False)
        self.assertIn("refiner.provider='openai'", str(cm_apikey_ref.exception))
        self.assertNotIn("refiner.provider", str(cm_apikey_asr.exception))

        # Turn auth error helper also respects require_audio=True vs False
        turn_asr_auth = codex_mod._codex_error_from_turn_failed(
            {"error": {"message": "HTTP 401 unauthorized"}}, require_audio=True
        )
        turn_ref_auth = codex_mod._codex_error_from_turn_failed(
            {"error": {"message": "HTTP 401 unauthorized"}}, require_audio=False
        )
        self.assertNotIn("agent-voice-input auth login", str(turn_asr_auth))
        self.assertIn("agent-voice-input auth login", str(turn_ref_auth))

        # cli_ping._provider_auth_fix_hint is also stage-pure for codex-cli
        self.assertNotIn(
            "agent-voice-input auth login",
            cli_ping._provider_auth_fix_hint("codex-cli", stage="asr", cfg=cfg, env={}),
        )
        self.assertIn(
            "agent-voice-input auth login",
            cli_ping._provider_auth_fix_hint("codex-cli", stage="refiner", cfg=cfg, env={}),
        )

        # Drive _doctor_run_pings end-to-end with real audio handshake errors -> check text, JSON detail, and fixes
        for case_name, exc_obj, expected_fix_sub in (
            ("openai_base_url", cm_base_asr.exception, "openai_base_url"),
            ("not_logged_in", cm_nologin_asr.exception, "codex login"),
            ("api_key_auth", cm_apikey_asr.exception, "codex login"),
        ):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as td:
                env = {"HOME": td}
                st = cli_doctor._DoctorState(
                    cfg=cfg,
                    env=env,
                    creds=creds,
                    rt_dir=Path(td),
                    as_json=True,
                    all_secrets=(),
                    platform_kind="linux",
                    asr_ready=True,
                    eff_asr="codex-cli",
                    eff_asr_model="gpt-6.3-astra",
                    ref_ping_needed=False,
                )
                fail_detail = f"FAIL (42ms: {exc_obj})"
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=False),
                    mock.patch.object(
                        cli_ping, "_probe_stage_ping", return_value=("FAIL", 42, fail_detail)
                    ),
                ):
                    cli_doctor._doctor_run_pings(st, ping=True, remote_ping=False, transport=None)
                    json_buf = io.StringIO()
                    with redirect_stdout(json_buf):
                        cli_doctor._doctor_emit_json_report(st, include_ping=True)

                report = json.loads(json_buf.getvalue())
                rendered_text = "\n".join(st.lines_out)
                json_detail = report["ping"]["asr"]["detail"]
                joined_fixes = "\n".join(report["fixes"])

                self.assertEqual(report["ping"]["asr"]["status"], "FAIL")
                self.assertIn("[ping]      asr(codex-cli): FAIL", rendered_text)
                self.assertIn(expected_fix_sub, joined_fixes)
                for surface_name, surface_txt in (
                    ("terminal_text", rendered_text),
                    ("json_detail", json_detail),
                    ("fixes", joined_fixes),
                ):
                    self.assertNotIn("refiner.provider", surface_txt, f"{case_name}:{surface_name}")
                    self.assertNotIn(
                        "agent-voice-input auth login", surface_txt, f"{case_name}:{surface_name}"
                    )

    def test_ping_failure_fix_hint_stage_asr_vs_refiner_for_codex_cli(self) -> None:
        from agent_voice_input import _os_compat, cli_doctor

        cfg = Config(asr=AsrConfig(provider="codex-cli"), refiner=RefinerConfig(provider="codex-cli"))
        env = {"HOME": "/nonexistent-test-home"}

        asr_cases = (
            ("openai_base_url is set in config.toml", "openai_base_url"),
            ("codex-cli model/list returned no audio-capable models", "audio-capable"),
            ("HTTP 429 usage_limit_exceeded", "chatgpt.com/settings/usage"),
            ("unknown codex-cli audio model 'gpt-9' (available audio: gpt-realtime)", "[asr].model"),
            ("codex CLI not found in PATH", "CODEX_BIN"),
            ("HTTP 401 not logged in", "codex login"),
            ("unexpected app-server error", "codex login status"),
        )
        for detail, expected_sub in asr_cases:
            with self.subTest(asr_detail=detail):
                with mock.patch.object(_os_compat, "is_windows", return_value=False):
                    hint = cli_doctor._ping_failure_fix_hint(
                        detail, provider="codex-cli", env=env, cfg=cfg, stage="asr"
                    )
                self.assertIsNotNone(hint)
                assert hint is not None
                self.assertIn(expected_sub, hint)
                self.assertIn("[asr]", hint)
                self.assertIn("openrouter", hint)
                self.assertNotIn("agent-voice-input auth login", hint)
                self.assertNotIn("refiner.provider", hint)

        # Windows missing_cli ASR ping hint: unset CODEX_BIN mentions auto-discovery prerequisite;
        # explicit broken CODEX_BIN prioritizes checking/unsetting CODEX_BIN.
        with mock.patch.object(_os_compat, "is_windows", return_value=True):
            win_asr_hint = cli_doctor._ping_failure_fix_hint(
                "codex CLI not found", provider="codex-cli", env=env, cfg=cfg, stage="asr"
            )
            win_asr_hint_env = cli_doctor._ping_failure_fix_hint(
                "codex CLI not found",
                provider="codex-cli",
                env={**env, "CODEX_BIN": r"C:\missing\codex.exe"},
                cfg=cfg,
                stage="asr",
            )
        with mock.patch.object(_os_compat, "is_windows", return_value=False):
            posix_asr_hint_env = cli_doctor._ping_failure_fix_hint(
                "codex CLI not found",
                provider="codex-cli",
                env={**env, "CODEX_BIN": "/missing/codex"},
                cfg=cfg,
                stage="asr",
            )
        self.assertIsNotNone(win_asr_hint)
        self.assertIsNotNone(win_asr_hint_env)
        self.assertIsNotNone(posix_asr_hint_env)
        assert win_asr_hint and win_asr_hint_env and posix_asr_hint_env
        self.assertIn("Microsoft Store", win_asr_hint)
        self.assertIn("codex.exe", win_asr_hint)
        self.assertIn("when CODEX_BIN is unset", win_asr_hint)
        self.assertNotIn("agent-voice-input auth login", win_asr_hint)
        self.assertIn("check or unset CODEX_BIN", win_asr_hint_env)
        self.assertIn("requires CODEX_BIN to be unset", win_asr_hint_env)
        self.assertIn("check or unset CODEX_BIN", posix_asr_hint_env)

        # Refiner stage continues to suggest auth login / [refiner].provider
        ref_auth = cli_doctor._ping_failure_fix_hint(
            "HTTP 401 not logged in", provider="codex-cli", env=env, cfg=cfg, stage="refiner"
        )
        self.assertIsNotNone(ref_auth)
        assert ref_auth is not None
        self.assertIn("agent-voice-input auth login", ref_auth)

        ref_quota = cli_doctor._ping_failure_fix_hint(
            "HTTP 429 usage_limit_exceeded", provider="codex-cli", env=env, cfg=cfg, stage="refiner"
        )
        self.assertIsNotNone(ref_quota)
        assert ref_quota is not None
        self.assertIn("[refiner].provider", ref_quota)

        ref_base = cli_doctor._ping_failure_fix_hint(
            "openai_base_url is set", provider="codex-cli", env=env, cfg=cfg, stage="refiner"
        )
        self.assertIsNotNone(ref_base)
        assert ref_base is not None
        self.assertIn("agent-voice-input auth login", ref_base)

    def test_doctor_windows_missing_codex_cli_mentions_microsoft_store_desktop_app(self) -> None:
        from agent_voice_input import _os_compat, cli_doctor

        cfg = Config(asr=AsrConfig(provider="codex-cli"), refiner=RefinerConfig(provider="codex-cli"))
        creds = resolve_credentials(cfg, {})
        missing_status = {"state": "missing_cli", "bin": "", "reason": "codex CLI not found"}

        def _make_pipeline() -> dict[str, object]:
            return {
                "asr": {
                    "configured_provider": "codex-cli",
                    "provider": "codex-cli",
                    "model": "gpt-6.3-astra",
                    "api": "codex-app-server",
                    "effort": "low",
                    "ready": False,
                    "single_hop": True,
                    "reason": "codex CLI not found",
                    "alternatives": [],
                    "codex_cli_state": "missing_cli",
                },
                "refiner": {
                    "configured_provider": "codex-cli",
                    "provider": "codex-cli",
                    "model": "gpt-6.3-astra",
                    "api": "codex-app-server",
                    "effort": "low",
                    "ready": False,
                    "bypassed": False,
                    "reason": "codex CLI not found",
                    "alternatives": [],
                    "codex_cli_state": "missing_cli",
                },
                "summary": "",
            }

        with tempfile.TemporaryDirectory() as td:
            # 1. Windows without CODEX_BIN -> Store auto-discovery explicitly notes "when CODEX_BIN is unset"
            st = cli_doctor._DoctorState(
                cfg=cfg,
                env={"HOME": td},
                creds=creds,
                rt_dir=Path(td),
                as_json=True,
                all_secrets=(),
                platform_kind="windows",
                codex_cli_status=missing_status,
                pipeline=_make_pipeline(),
            )
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                cli_doctor._doctor_check_asr(st)
                cli_doctor._doctor_check_refiner(st)

            joined = "\n".join(st.lines_out)
            self.assertIn("Microsoft Store ChatGPT/Codex desktop app", joined)
            self.assertIn("codex.exe", joined)
            self.assertIn("when CODEX_BIN is unset", joined)
            self.assertTrue(
                any(
                    "Microsoft Store" in f and "switch [asr].provider" in f and "API key" in f
                    for f in st.fixes
                )
            )
            self.assertTrue(any("Microsoft Store" in f and "refiner.provider" in f for f in st.fixes))

            # 2. Windows with broken CODEX_BIN -> prioritizes check/unset CODEX_BIN & explains Store skip
            st_env = cli_doctor._DoctorState(
                cfg=cfg,
                env={"HOME": td, "CODEX_BIN": r"C:\missing\codex.exe"},
                creds=creds,
                rt_dir=Path(td),
                as_json=True,
                all_secrets=(),
                platform_kind="windows",
                codex_cli_status=missing_status,
                pipeline=_make_pipeline(),
            )
            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                cli_doctor._doctor_check_asr(st_env)
                cli_doctor._doctor_check_refiner(st_env)

            joined_env = "\n".join(st_env.lines_out)
            self.assertIn("auto-discovery is skipped while CODEX_BIN is set", joined_env)
            self.assertTrue(
                any(
                    "check or unset CODEX_BIN" in f and "switch [asr].provider" in f and "API key" in f
                    for f in st_env.fixes
                )
            )
            self.assertTrue(
                any("check or unset CODEX_BIN" in f and "refiner.provider" in f for f in st_env.fixes)
            )

            # 3. POSIX with broken CODEX_BIN -> prioritizes check/unset CODEX_BIN
            st_posix_env = cli_doctor._DoctorState(
                cfg=cfg,
                env={"HOME": td, "CODEX_BIN": "/missing/codex"},
                creds=creds,
                rt_dir=Path(td),
                as_json=True,
                all_secrets=(),
                platform_kind="linux",
                codex_cli_status=missing_status,
                pipeline=_make_pipeline(),
            )
            with mock.patch.object(_os_compat, "is_windows", return_value=False):
                cli_doctor._doctor_check_asr(st_posix_env)
                cli_doctor._doctor_check_refiner(st_posix_env)

            joined_posix = "\n".join(st_posix_env.lines_out)
            self.assertIn("CODEX_BIN not found and codex CLI not found in PATH", joined_posix)
            self.assertTrue(any("check or unset CODEX_BIN" in f for f in st_posix_env.fixes))

            # 4. R2 P2-3: Explicit asr.provider="codex-cli" auth/probe failures instruct switching [asr].provider + API key
            for state_name in ("not_logged_in", "other_auth", "error"):
                pipe_state = _make_pipeline()
                pipe_state["asr"]["codex_cli_state"] = state_name  # type: ignore[index]
                st_auth = cli_doctor._DoctorState(
                    cfg=cfg,
                    env={"HOME": td},
                    creds=creds,
                    rt_dir=Path(td),
                    as_json=True,
                    all_secrets=(),
                    platform_kind="linux",
                    codex_cli_status={"state": state_name, "bin": "/usr/bin/codex", "reason": "probe err"},
                    pipeline=pipe_state,
                )
                with mock.patch.object(_os_compat, "is_windows", return_value=False):
                    cli_doctor._doctor_check_asr(st_auth)
                self.assertTrue(
                    any(
                        "switch [asr].provider" in f and "openrouter / dashscope" in f and "API key" in f
                        for f in st_auth.fixes
                    ),
                    f"state={state_name}, fixes={st_auth.fixes!r}",
                )

    def test_codex_cli_max_chunk_sec_ffmpeg_available_vs_wav_fallback_400s_chunking(self) -> None:
        from agent_voice_input.audio_proc import SINGLE_HOP_MAX_CHUNK_SEC, pack_pcm16_mono_wav
        from agent_voice_input.daemon_pipeline import _transcribe_wav_chunks

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _, _, env, rt_dir = _setup_fake_codex(td_path, {"replies": ["ok"]})
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov = create_asr_provider(cfg, env=env, runtime_dir=rt_dir)
            self.assertIsInstance(prov, CodexCliAudioProvider)
            try:
                # 1. Dynamic property checks against audio_proc.resolve_ffmpeg_bin
                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/opt/homebrew/bin/ffmpeg",
                ):
                    self.assertEqual(prov.max_chunk_sec, SINGLE_HOP_MAX_CHUNK_SEC)
                    self.assertEqual(prov.max_chunk_sec, 610.0)
                for err in (AudioError("no ffmpeg"), FileNotFoundError("no ffmpeg")):
                    with mock.patch(
                        "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                        side_effect=err,
                    ):
                        self.assertEqual(prov.max_chunk_sec, CODEX_CLI_ASR_MAX_CHUNK_SEC)
                        self.assertEqual(prov.max_chunk_sec, 180.0)
                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="",
                ):
                    self.assertEqual(prov.max_chunk_sec, CODEX_CLI_ASR_MAX_CHUNK_SEC)

                # 2. 400s WAV (3 voiced segments separated by 1s silent pauses):
                #    - with ffmpeg -> 1 chunk (<= 610s)
                #    - without ffmpeg -> splits into >= 3 chunks (each <= 180s)
                voiced_130s = struct.pack("<h", 1400) * (130 * 16000)
                voiced_138s = struct.pack("<h", 1400) * (138 * 16000)
                pause_1s = b"\x00\x00" * 16000
                wav_400s = pack_pcm16_mono_wav(
                    voiced_130s + pause_1s + voiced_130s + pause_1s + voiced_138s
                )

                seen_lens: list[int] = []

                def _fake_transcribe(chunk_wav: bytes, **_kw: object) -> AsrResult:
                    seen_lens.append(len(chunk_wav))
                    return AsrResult(
                        text=f"seg{len(seen_lens)}",
                        provider="codex-cli",
                        model="gpt-6.3-astra",
                        latency_ms=5,
                        is_single_hop_refined=True,
                    )

                with mock.patch.object(prov, "transcribe", side_effect=_fake_transcribe):
                    with mock.patch(
                        "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                        return_value="/usr/bin/ffmpeg",
                    ):
                        res_ff, n_ff, secs_ff = _transcribe_wav_chunks(
                            wav_400s,
                            eff_asr=prov,
                            asr_ctx=None,
                            floor_dbfs=-50.0,
                            max_chunk_sec=None,
                        )
                    self.assertEqual(n_ff, 1)
                    self.assertEqual(secs_ff, ())
                    self.assertEqual(len(seen_lens), 1)
                    self.assertEqual(len(res_ff.chunk_ms), 1)

                    seen_lens.clear()
                    with mock.patch(
                        "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                        side_effect=AudioError("ffmpeg binary not found"),
                    ):
                        res_wav, n_wav, secs_wav = _transcribe_wav_chunks(
                            wav_400s,
                            eff_asr=prov,
                            asr_ctx=None,
                            floor_dbfs=-50.0,
                            max_chunk_sec=None,
                        )
                    self.assertGreaterEqual(n_wav, 3)
                    self.assertEqual(len(seen_lens), n_wav)
                    self.assertEqual(len(secs_wav), n_wav)
                    self.assertEqual(len(res_wav.chunk_ms), n_wav)
                    self.assertTrue(
                        all(s <= CODEX_CLI_ASR_MAX_CHUNK_SEC + 0.5 for s in secs_wav),
                        secs_wav,
                    )
            finally:
                prov.close()

    def test_codex_cli_wav_fallback_resplits_over_180s_and_preserves_contract(self) -> None:
        import base64

        from agent_voice_input.asr_base import (
            AsrRechunkRequiredError,
            effective_single_hop_timeout_sec,
        )
        from agent_voice_input.asr_providers import _try_read_wav_duration_sec
        from agent_voice_input.audio_proc import pack_pcm16_mono_wav
        from agent_voice_input.cancel import OperationCancelled
        from agent_voice_input.daemon_pipeline import _Stage1State, _transcribe_wav_chunks

        voiced_130s = struct.pack("<h", 1400) * (130 * 16000)
        voiced_138s = struct.pack("<h", 1400) * (138 * 16000)
        pause_1s = b"\x00\x00" * 16000
        wav_400s = pack_pcm16_mono_wav(
            voiced_130s + pause_1s + voiced_130s + pause_1s + voiced_138s
        )
        ctx = AsrContext(
            hotwords=["KestrelDB"],
            personal_hotwords=("KestrelDB",),
            manual_hotwords_loaded=True,
            hotwords_bucketed=True,
            session_key="claude:sess-400s",
            context_blocks=(
                "<vocabulary_hints>\nKestrelDB\n</vocabulary_hints>",
                "<session_reference_log>\nhi\n</session_reference_log>",
            ),
            git_block="<workspace_git_status>\nbranch main\n</workspace_git_status>",
            single_hop_prepared=True,
        )

        # 1. Direct CodexCliAudioProvider.transcribe() on >180s WAV when MP3 fails -> raises
        #    AsrRechunkRequiredError(180.0) (subclass of AsrError) before sending any request.
        with tempfile.TemporaryDirectory() as td:
            _, _, env, rt_dir = _setup_fake_codex(Path(td), {"replies": ["ok"]})
            cfg = Config(asr=AsrConfig(provider="codex-cli", timeout_sec=60.0, max_retries=0))
            prov = create_asr_provider(cfg, env=env, runtime_dir=rt_dir)
            self.assertIsInstance(prov, CodexCliAudioProvider)
            try:
                with mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    return_value=None,
                ), mock.patch.object(prov._engine, "transcribe_audio") as mock_eng:
                    with self.assertRaises(AsrRechunkRequiredError) as cm_direct:
                        prov.transcribe(wav_400s, context=ctx)
                    self.assertIsInstance(cm_direct.exception, AsrError)
                    self.assertEqual(cm_direct.exception.max_chunk_sec, CODEX_CLI_ASR_MAX_CHUNK_SEC)
                    self.assertEqual(cm_direct.exception.retry_kind, "never")
                    self.assertFalse(cm_direct.exception.request_sent)
                    self.assertEqual(mock_eng.call_count, 0)

                    # Non-WAV byte-length fallback duration estimate also fails closed cleanly
                    fake_long_bytes = b"NOTWAV" + b"\x00" * (185 * 32000)
                    with self.assertRaises(AsrRechunkRequiredError) as cm_nonwav:
                        prov.transcribe(fake_long_bytes, context=ctx)
                    self.assertEqual(cm_nonwav.exception.max_chunk_sec, CODEX_CLI_ASR_MAX_CHUNK_SEC)
                    self.assertFalse(cm_nonwav.exception.request_sent)
                    self.assertEqual(mock_eng.call_count, 0)

                # 2. E2E through _transcribe_wav_chunks() + real CodexCliAudioProvider.transcribe():
                #    ffmpeg exists (max_chunk_sec=610s -> initial 1 chunk), MP3 encoding returns None ->
                #    outer _transcribe_wav_chunks catches AsrRechunkRequiredError and re-splits at 180s
                #    into 3 serial chunks with full usage/text/timing/budget fidelity.
                recorded_calls: list[dict[str, object]] = []
                seg_texts = ["第一段内容", "second part", "tail piece"]

                def _fake_engine_transcribe(audio_data_url: str, **kw: object) -> AsrResult:
                    idx = len(recorded_calls)
                    recorded_calls.append({"audio_data_url": audio_data_url, **kw})
                    return AsrResult(
                        text=seg_texts[idx],
                        provider="codex-cli",
                        model="gpt-6.3-astra",
                        latency_ms=10 + idx,
                        is_single_hop_refined=True,
                        retries=1 if idx == 0 else 0,
                        input_tokens=100 + idx * 10,
                        cached_input_tokens=80 if idx > 0 else 0,
                        output_tokens=20 + idx,
                        reasoning_tokens=5,
                        context_chars=int(kw.get("context_chars", 0)),
                        context_chunks=int(kw.get("context_chunks", 0)),
                        audio_tokens=50 + idx,
                        request_id=f"req-{idx}",
                        duration_ms=1000,
                        retry_reasons=("retry_transient",) if idx == 0 else (),
                        init_ms=15 if idx == 0 else 0,
                        lock_wait_ms=2,
                        used_prior_session=(idx == 0),
                        thought_chunks=1,
                        thought_chars=12,
                    )

                st_rechunk = _Stage1State(t_total0=0.0)
                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    return_value=None,
                ), mock.patch.object(
                    prov._engine, "transcribe_audio", side_effect=_fake_engine_transcribe
                ):
                    res, chunk_cnt, chunk_secs = _transcribe_wav_chunks(
                        wav_400s,
                        eff_asr=prov,
                        asr_ctx=ctx,
                        floor_dbfs=-50.0,
                        max_chunk_sec=None,
                        state_out=st_rechunk,
                    )

                self.assertEqual(chunk_cnt, 3)
                self.assertEqual(len(chunk_secs), 3)
                self.assertTrue(all(s <= CODEX_CLI_ASR_MAX_CHUNK_SEC for s in chunk_secs), chunk_secs)
                self.assertEqual(len(res.chunk_ms), 3)
                self.assertEqual(st_rechunk.asr_chunks, 3)
                self.assertEqual(st_rechunk.asr_chunk_secs, chunk_secs)
                self.assertEqual(st_rechunk.asr_chunk_ms, res.chunk_ms)
                self.assertEqual(len(recorded_calls), 3)
                for call in recorded_calls:
                    url = str(call["audio_data_url"])
                    self.assertTrue(url.startswith("data:audio/wav;base64,"), url[:40])
                    raw_sub = base64.b64decode(url.split(",", 1)[1])
                    sub_dur = _try_read_wav_duration_sec(raw_sub)
                    self.assertIsNotNone(sub_dur)
                    self.assertLessEqual(float(sub_dur), CODEX_CLI_ASR_MAX_CHUNK_SEC)
                    self.assertEqual(
                        call["timeout_sec"],
                        effective_single_hop_timeout_sec(cfg.asr.timeout_sec, raw_sub),
                    )
                    self.assertEqual(call["session_key"], "claude:sess-400s")
                    self.assertEqual(call["context_blocks"], list(ctx.context_blocks))
                    self.assertIn("branch main", str(call["dynamic_tail"]))

                self.assertEqual(res.text, "第一段内容，second part tail piece")
                self.assertEqual(res.missed_chunks, 0)
                self.assertEqual(res.input_tokens, 330)
                self.assertEqual(res.cached_input_tokens, 160)
                self.assertEqual(res.output_tokens, 63)
                self.assertEqual(res.reasoning_tokens, 15)
                self.assertEqual(res.audio_tokens, 153)
                self.assertEqual(res.retries, 1)
                self.assertEqual(res.retry_reasons, ("retry_transient",))
                self.assertEqual(res.init_ms, 15)
                self.assertEqual(res.lock_wait_ms, 6)
                self.assertTrue(res.used_prior_session)
                self.assertEqual(res.thought_chunks, 3)
                self.assertEqual(res.thought_chars, 36)
                self.assertEqual(res.request_id, "req-0,req-1,req-2")
                self.assertEqual(res.duration_ms, 3000)

                # 3. P1 regression: voiced empty sub-chunk increments missed_chunks (>=1),
                #    whereas a pure-silence sub-chunk returning "" does NOT false-positive.
                voiced_empty_replies = iter(["第一段", "", "第三段"])

                def _voiced_empty_engine(audio_data_url: str, **_kw: object) -> AsrResult:
                    del audio_data_url
                    return AsrResult(
                        text=next(voiced_empty_replies),
                        provider="codex-cli",
                        model="gpt-6.3-astra",
                        latency_ms=5,
                        is_single_hop_refined=True,
                    )

                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    return_value=None,
                ), mock.patch.object(
                    prov._engine, "transcribe_audio", side_effect=_voiced_empty_engine
                ):
                    res_missed, n_missed, _ = _transcribe_wav_chunks(
                        wav_400s,
                        eff_asr=prov,
                        asr_ctx=ctx,
                        floor_dbfs=-50.0,
                        max_chunk_sec=None,
                    )
                self.assertEqual(n_missed, 3)
                self.assertEqual(res_missed.missed_chunks, 1)
                self.assertEqual(res_missed.text, "第一段，第三段")

                # Pure-silence middle chunk (170s voiced + 190s silence + 40s voiced -> middle chunk
                # falls strictly inside the silent span) returning "" -> missed_chunks == 0
                voiced_170s = struct.pack("<h", 1400) * (170 * 16000)
                silent_190s = b"\x00\x00" * (190 * 16000)
                voiced_40s = struct.pack("<h", 1400) * (40 * 16000)
                wav_400s_silent_mid = pack_pcm16_mono_wav(
                    voiced_170s + silent_190s + voiced_40s
                )
                silent_empty_replies = iter(["第一段", "", "第三段"])

                def _silent_empty_engine(audio_data_url: str, **_kw: object) -> AsrResult:
                    del audio_data_url
                    return AsrResult(
                        text=next(silent_empty_replies),
                        provider="codex-cli",
                        model="gpt-6.3-astra",
                        latency_ms=5,
                        is_single_hop_refined=True,
                    )

                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    return_value=None,
                ), mock.patch.object(
                    prov._engine, "transcribe_audio", side_effect=_silent_empty_engine
                ):
                    res_sil, n_sil, _ = _transcribe_wav_chunks(
                        wav_400s_silent_mid,
                        eff_asr=prov,
                        asr_ctx=ctx,
                        floor_dbfs=-50.0,
                        max_chunk_sec=None,
                    )
                self.assertEqual(n_sil, 3)
                self.assertEqual(res_sil.missed_chunks, 0)
                self.assertEqual(res_sil.text, "第一段，第三段")
            finally:
                prov.close()

        # 4. P0 regression (real CodexCliRefiner + fake codex app-server):
        #    400s WAV with ffmpeg present + MP3 encoding failure -> outer re-split into 3 chunks;
        #    chunks 1 + 2 form a cross-chunk secret -> thr-1 is IMMEDIATELY evicted & unsubscribed
        #    before chunk 3 runs, and also when chunk 3 is cancelled or fails!
        sec_ctx = AsrContext(mode="agent", session_key="codex:rechunk-p0-sec")

        # 4a. Normal 3-chunk completion -> turns run on [thr-1, thr-1, thr-2]
        with tempfile.TemporaryDirectory() as td:
            _, log_a, env_a, rt_a = _setup_fake_codex(
                Path(td),
                {
                    "compact_log": True,
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "clean third chunk",
                    ],
                },
            )
            cfg_a = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov_a = CodexCliAudioProvider(cfg_a, resolve_credentials(cfg_a, env_a), env=env_a, runtime_dir=rt_a)
            try:
                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    return_value=None,
                ):
                    res_a, n_a, _ = _transcribe_wav_chunks(
                        wav_400s,
                        eff_asr=prov_a,
                        asr_ctx=sec_ctx,
                        floor_dbfs=-50.0,
                        max_chunk_sec=None,
                    )
                self.assertEqual(n_a, 3)
                self.assertEqual(len(res_a.chunk_ms), 3)
                self.assertIn("clean third chunk", res_a.text)
                evs_a = _read_log(log_a)
                turns_a = [e for e in evs_a if e["event"] == "turn/start"]
                self.assertEqual([t["threadId"] for t in turns_a], ["thr-1", "thr-1", "thr-2"])
                self.assertTrue(
                    any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs_a)
                )
            finally:
                prov_a.close()

        # 4b. Cancel right before chunk 3 after chunks 1 + 2 formed secret -> thr-1 already evicted
        with tempfile.TemporaryDirectory() as td:
            _, log_b, env_b, rt_b = _setup_fake_codex(
                Path(td),
                {
                    "compact_log": True,
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "after cancel clean",
                    ],
                },
            )
            cfg_b = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov_b = CodexCliAudioProvider(cfg_b, resolve_credentials(cfg_b, env_b), env=env_b, runtime_dir=rt_b)
            try:
                tok_b = CancelToken()
                # Call 1: 400s WAV (falls back to WAV -> triggers AsrRechunkRequiredError)
                # Calls 2 & 3: chunk 0 & chunk 1 (fall back to WAV and succeed -> secret evicted)
                # Call 4: chunk 2 -> cancel before request
                mp3_calls = [0]

                def _mp3_fail_then_cancel(*_a: object, **_kw: object) -> None:
                    mp3_calls[0] += 1
                    if mp3_calls[0] == 4:
                        tok_b.cancel("user_cancel")
                    return None

                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    side_effect=_mp3_fail_then_cancel,
                ):
                    with self.assertRaises(OperationCancelled):
                        _transcribe_wav_chunks(
                            wav_400s,
                            eff_asr=prov_b,
                            asr_ctx=sec_ctx,
                            floor_dbfs=-50.0,
                            max_chunk_sec=None,
                            cancel_token=tok_b,
                        )
                self.assertEqual(len(prov_b._engine._threads), 0)
                evs_b = _read_log(log_b)
                self.assertTrue(
                    any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs_b)
                )
                r_after = prov_b.transcribe(_make_wav_bytes(0.15), context=sec_ctx)
                self.assertEqual(r_after.text, "after cancel clean")
                turns_b = [e for e in _read_log(log_b) if e["event"] == "turn/start"]
                self.assertEqual([t["threadId"] for t in turns_b], ["thr-1", "thr-1", "thr-2"])
            finally:
                prov_b.close()

        # 4c. Error on chunk 3 after chunks 1 + 2 formed secret -> thr-1 already evicted
        with tempfile.TemporaryDirectory() as td:
            _, log_c, env_c, rt_c = _setup_fake_codex(
                Path(td),
                {
                    "compact_log": True,
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "unused",
                    ],
                    "turn_start_rpc_errors": [
                        None,
                        None,
                        {"code": 400, "message": "audio payload too large"},
                    ],
                },
            )
            cfg_c = Config(asr=AsrConfig(provider="codex-cli", max_retries=0))
            prov_c = CodexCliAudioProvider(cfg_c, resolve_credentials(cfg_c, env_c), env=env_c, runtime_dir=rt_c)
            try:
                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    return_value=None,
                ):
                    with self.assertRaises(AsrError):
                        _transcribe_wav_chunks(
                            wav_400s,
                            eff_asr=prov_c,
                            asr_ctx=sec_ctx,
                            floor_dbfs=-50.0,
                            max_chunk_sec=None,
                        )
                self.assertTrue(all(not s.thread_id for s in prov_c._engine._threads.values()))
                evs_c = _read_log(log_c)
                self.assertTrue(
                    any(e["event"] == "thread/unsubscribe" and e["threadId"] == "thr-1" for e in evs_c)
                )
                turns_c = [e for e in evs_c if e["event"] == "turn/start"]
                self.assertEqual([t["threadId"] for t in turns_c], ["thr-1", "thr-1", "thr-2"])
            finally:
                prov_c.close()

        # 5. Infinite recursion guard: a provider that always raises AsrRechunkRequiredError
        #    even after re-chunking recurses at most once and surfaces clean AsrError.
        class _AlwaysRechunkStub:
            provider_name = "codex-cli"
            single_hop = True
            max_chunk_sec = 610.0
            max_chunk_concurrency = 1

            def __init__(self) -> None:
                self.calls = 0

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                self.calls += 1
                raise AsrRechunkRequiredError(180.0)

        short_wav = _make_wav_bytes(1.0)
        stub_loop = _AlwaysRechunkStub()
        st_loop = _Stage1State(t_total0=0.0)
        with self.assertRaises(AsrRechunkRequiredError) as cm_loop:
            _transcribe_wav_chunks(
                short_wav,
                eff_asr=stub_loop,  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=None,
                state_out=st_loop,
            )
        self.assertEqual(stub_loop.calls, 2, "must attempt re-chunking at most once")
        self.assertIsInstance(cm_loop.exception, AsrError)
        self.assertEqual(st_loop.asr_chunks, 1)
        self.assertEqual(len(st_loop.asr_chunk_ms), 1)

        # Non-shrinking max_chunk_sec (exc.max_chunk_sec >= eff_max_chunk_sec) never recurses
        stub_noop = _AlwaysRechunkStub()
        with self.assertRaises(AsrRechunkRequiredError):
            _transcribe_wav_chunks(
                short_wav,
                eff_asr=stub_noop,  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=180.0,
            )
        self.assertEqual(stub_noop.calls, 1)

    def test_codex_cli_multichunk_serial_in_place_rechunk_620s_and_900s(self) -> None:
        import base64

        from agent_voice_input.asr_base import AsrRechunkRequiredError
        from agent_voice_input.asr_providers import _try_read_wav_duration_sec
        from agent_voice_input.audio_proc import inspect_wav_chunks, pack_pcm16_mono_wav
        from agent_voice_input.daemon_pipeline import _Stage1State, _transcribe_wav_chunks

        pause_1s = b"\x00\x00" * 16000
        voiced_150s = struct.pack("<h", 1400) * (150 * 16000)
        voiced_120s = struct.pack("<h", 1400) * (120 * 16000)
        voiced_47s = struct.pack("<h", 1400) * (47 * 16000)
        # 620s: 150 + 1 + 150 + 1 + 150 + 1 + 120 + 1 + 46 -> at 610s splits into 2 chunks:
        # chunk 0 (~573s > 180s) and chunk 1 (~47s <= 180s)
        wav_620s = pack_pcm16_mono_wav(
            voiced_150s
            + pause_1s
            + voiced_150s
            + pause_1s
            + voiced_150s
            + pause_1s
            + voiced_120s
            + pause_1s
            + voiced_47s
        )
        init_620 = inspect_wav_chunks(wav_620s, max_chunk_sec=610.0, floor_dbfs=-50.0)
        self.assertEqual(len(init_620), 2)
        self.assertGreater(init_620[0].duration_sec, CODEX_CLI_ASR_MAX_CHUNK_SEC)

        # 900s: 590s + 1s + 150s + 1s + 158s -> at 610s splits into 2 chunks:
        # chunk 0 (~590s) and chunk 1 (~310s > 180s)
        voiced_590s = struct.pack("<h", 1400) * (590 * 16000)
        voiced_158s = struct.pack("<h", 1400) * (158 * 16000)
        wav_900s = pack_pcm16_mono_wav(
            voiced_590s + pause_1s + voiced_150s + pause_1s + voiced_158s
        )
        init_900 = inspect_wav_chunks(wav_900s, max_chunk_sec=610.0, floor_dbfs=-50.0)
        self.assertEqual(len(init_900), 2)
        self.assertGreater(init_900[0].duration_sec, CODEX_CLI_ASR_MAX_CHUNK_SEC)
        self.assertGreater(init_900[1].duration_sec, CODEX_CLI_ASR_MAX_CHUNK_SEC)

        ctx = AsrContext(mode="agent", session_key="codex:rechunk-multi")

        with tempfile.TemporaryDirectory() as td:
            _, _, env, rt_dir = _setup_fake_codex(Path(td), {"replies": ["ok"]})
            cfg = Config(asr=AsrConfig(provider="codex-cli", timeout_sec=60.0, max_retries=0))
            prov = create_asr_provider(cfg, env=env, runtime_dir=rt_dir)
            self.assertIsInstance(prov, CodexCliAudioProvider)
            try:
                # 1. 620s: chunk 0 MP3 encode fails -> re-splits in place into <=180s WAV sub-chunks;
                #    chunk 1 runs normally right after them.
                calls_620: list[tuple[str, float | None]] = []

                def _enc_620(chunk_wav: bytes, **_kw: object) -> bytes | None:
                    dur = _try_read_wav_duration_sec(chunk_wav) or 0.0
                    # Fail MP3 encoding for chunk 0 (>180s) and its WAV sub-chunks, succeed on short tail
                    return b"FAKE_MP3" if dur < 60.0 else None

                def _eng_620(audio_data_url: str, **_kw: object) -> AsrResult:
                    idx = len(calls_620)
                    fmt = "mp3" if audio_data_url.startswith("data:audio/mp3;") else "wav"
                    raw = base64.b64decode(audio_data_url.split(",", 1)[1])
                    dur = _try_read_wav_duration_sec(raw) if fmt == "wav" else None
                    calls_620.append((fmt, dur))
                    return AsrResult(
                        text=f"p{idx}",
                        provider="codex-cli",
                        model="gpt-6.3-astra",
                        latency_ms=10,
                        is_single_hop_refined=True,
                        input_tokens=100,
                        output_tokens=10,
                    )

                st_620 = _Stage1State(t_total0=0.0)
                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    side_effect=_enc_620,
                ), mock.patch.object(
                    prov._engine, "transcribe_audio", side_effect=_eng_620
                ):
                    res_620, n_620, secs_620 = _transcribe_wav_chunks(
                        wav_620s,
                        eff_asr=prov,
                        asr_ctx=ctx,
                        floor_dbfs=-50.0,
                        max_chunk_sec=None,
                        state_out=st_620,
                    )

                expected_sub0 = inspect_wav_chunks(
                    init_620[0].wav_bytes,
                    max_chunk_sec=CODEX_CLI_ASR_MAX_CHUNK_SEC,
                    floor_dbfs=-50.0,
                )
                expected_n_620 = len(expected_sub0) + 1
                self.assertEqual(n_620, expected_n_620)
                self.assertEqual(len(secs_620), expected_n_620)
                self.assertEqual(len(res_620.chunk_ms), expected_n_620)
                self.assertEqual(st_620.asr_chunks, expected_n_620)
                self.assertEqual(st_620.asr_chunk_secs, secs_620)
                self.assertEqual(st_620.asr_chunk_ms, res_620.chunk_ms)
                self.assertEqual(len(calls_620), expected_n_620)
                for fmt, dur in calls_620[:-1]:
                    self.assertEqual(fmt, "wav")
                    self.assertIsNotNone(dur)
                    self.assertLessEqual(float(dur), CODEX_CLI_ASR_MAX_CHUNK_SEC)
                self.assertEqual(calls_620[-1][0], "mp3")
                self.assertEqual(
                    res_620.text,
                    " ".join(f"p{i}" for i in range(expected_n_620)),
                )
                self.assertEqual(res_620.input_tokens, 100 * expected_n_620)

                # 2. 900s: chunk 0 (~590s) MP3 succeeds, chunk 1 (~310s) MP3 fails ->
                #    chunk 0 is preserved (never re-sent), chunk 1 re-splits in place into 2 sub-chunks;
                #    cross-chunk secret across chunk 0 + sub-chunk 1a evicts thread BEFORE sub-chunk 1b;
                #    voiced empty sub-chunk 1b increments missed_chunks == 1; chunk_count/chunk_secs/
                #    chunk_ms/retries/usage stay exact; clock accounts for chunk 1 failed MP3 wait!
                clk_now = [100.0]

                def _clk_900() -> float:
                    return clk_now[0]

                enc_calls_900 = [0]

                def _enc_900(chunk_wav: bytes, **_kw: object) -> bytes | None:
                    enc_calls_900[0] += 1
                    dur = _try_read_wav_duration_sec(chunk_wav) or 0.0
                    if enc_calls_900[0] == 1:
                        # Chunk 0 (~590s) MP3 succeeds
                        return b"FAKE_MP3_CHUNK0"
                    if dur > CODEX_CLI_ASR_MAX_CHUNK_SEC:
                        # Chunk 1 (~310s) MP3 fails after 15s wait
                        clk_now[0] += 15.0
                        return None
                    return None

                drop_events: list[int] = []
                orig_drop = prov.drop_audio_thread

                def _spy_drop(drop_ctx: object) -> None:
                    drop_events.append(len(calls_900))
                    orig_drop(drop_ctx)  # type: ignore[arg-type]

                calls_900: list[tuple[str, float | None]] = []
                # chunk 0 + sub-chunk 1a form a cross-chunk Bearer JWT secret; sub-chunk 1b is voiced empty
                replies_900 = [
                    ("token Bearer", 10.0, 1, ("retry_transient",), 200, 30),
                    ("eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890", 12.0, 0, (), 150, 20),
                    ("", 12.0, 0, (), 120, 0),
                ]

                def _eng_900(audio_data_url: str, **_kw: object) -> AsrResult:
                    idx = len(calls_900)
                    fmt = "mp3" if audio_data_url.startswith("data:audio/mp3;") else "wav"
                    raw = base64.b64decode(audio_data_url.split(",", 1)[1])
                    dur = _try_read_wav_duration_sec(raw) if fmt == "wav" else None
                    calls_900.append((fmt, dur))
                    txt, sec, r_cnt, r_tags, in_tok, out_tok = replies_900[idx]
                    clk_now[0] += sec
                    return AsrResult(
                        text=txt,
                        provider="codex-cli",
                        model="gpt-6.3-astra",
                        latency_ms=int(sec * 1000),
                        is_single_hop_refined=True,
                        retries=r_cnt,
                        retry_reasons=r_tags,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                    )

                st_900 = _Stage1State(t_total0=clk_now[0])
                prov.clock_fn = _clk_900
                with mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    side_effect=_enc_900,
                ), mock.patch.object(
                    prov, "drop_audio_thread", side_effect=_spy_drop
                ), mock.patch.object(
                    prov._engine, "transcribe_audio", side_effect=_eng_900
                ):
                    res_900, n_900, secs_900 = _transcribe_wav_chunks(
                        wav_900s,
                        eff_asr=prov,
                        asr_ctx=ctx,
                        floor_dbfs=-50.0,
                        max_chunk_sec=None,
                        state_out=st_900,
                        clock_fn=_clk_900,
                    )

                self.assertEqual(n_900, 3)
                self.assertEqual(len(secs_900), 3)
                self.assertGreater(secs_900[0], 500.0)
                self.assertLessEqual(secs_900[1], CODEX_CLI_ASR_MAX_CHUNK_SEC)
                self.assertLessEqual(secs_900[2], CODEX_CLI_ASR_MAX_CHUNK_SEC)
                self.assertEqual(len(calls_900), 3)
                self.assertEqual(calls_900[0][0], "mp3")
                self.assertEqual(calls_900[1][0], "wav")
                self.assertEqual(calls_900[2][0], "wav")
                # Cumulative secret evicted right after sub-chunk 1a (before sub-chunk 1b ran)
                self.assertEqual(drop_events, [2])
                # Voiced empty sub-chunk 1b detected as missed_chunks == 1
                self.assertEqual(res_900.missed_chunks, 1)
                self.assertEqual(res_900.retries, 1)
                self.assertEqual(res_900.retry_reasons, ("retry_transient",))
                self.assertEqual(res_900.input_tokens, 470)
                self.assertEqual(res_900.output_tokens, 50)
                # Total latency includes 10s (chunk 0) + 15s (chunk 1 failed MP3) + 12s + 12s = 49s
                self.assertEqual(res_900.latency_ms, 49000)
                self.assertEqual(res_900.chunk_ms, (10000, 12000, 12000))
                self.assertEqual(st_900.asr_chunks, 3)
                self.assertEqual(st_900.asr_chunk_secs, secs_900)
                self.assertEqual(st_900.asr_chunk_ms, (10000, 12000, 12000))
            finally:
                prov.close()

        # 3. Infinite-loop & parallel-path fail-closed guards on multi-chunk rechunk:
        #    - Serial chunk that was already rechunked raising AsrRechunkRequiredError -> fails as AsrError
        #    - Parallel (max_chunk_concurrency=2) chunk raising AsrRechunkRequiredError -> fails as AsrError
        class _MultiAlwaysRechunkStub:
            provider_name = "codex-cli"
            single_hop = True
            max_chunk_sec = 610.0

            def __init__(self, concurrency: int) -> None:
                self.max_chunk_concurrency = concurrency
                self.calls = 0

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                self.calls += 1
                raise AsrRechunkRequiredError(180.0)

        stub_ser_loop = _MultiAlwaysRechunkStub(concurrency=1)
        with self.assertRaises(AsrRechunkRequiredError) as cm_ser_loop:
            _transcribe_wav_chunks(
                wav_900s,
                eff_asr=stub_ser_loop,  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=None,
            )
        self.assertIsInstance(cm_ser_loop.exception, AsrError)
        # Call 1: chunk 0 (~590s) re-splits into sub-chunks marked rechunked=True;
        # Call 2: first sub-chunk raises again -> immediately fails without looping.
        self.assertEqual(stub_ser_loop.calls, 2)

        stub_par = _MultiAlwaysRechunkStub(concurrency=2)
        with self.assertRaises(AsrRechunkRequiredError) as cm_par:
            _transcribe_wav_chunks(
                wav_900s,
                eff_asr=stub_par,  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=None,
            )
        self.assertIsInstance(cm_par.exception, AsrError)
        self.assertLessEqual(stub_par.calls, 2)

    def test_codex_cli_rechunk_latency_ms_includes_initial_failed_mp3_encode(self) -> None:
        from agent_voice_input.audio_proc import (
            AudioGateResult,
            inspect_wav_chunks as real_inspect_wav_chunks,
            pack_pcm16_mono_wav,
        )
        from agent_voice_input.daemon_pipeline import (
            PipelineResult,
            _Stage1State,
            _transcribe_wav_chunks,
            build_pipeline_summary,
        )
        from agent_voice_input.diagnose import diagnose_record_flags
        from agent_voice_input.platform_common import PasteOutcome

        voiced_130s = struct.pack("<h", 1400) * (130 * 16000)
        voiced_138s = struct.pack("<h", 1400) * (138 * 16000)
        pause_1s = b"\x00\x00" * 16000
        wav_400s = pack_pcm16_mono_wav(
            voiced_130s + pause_1s + voiced_130s + pause_1s + voiced_138s
        )

        now = [500.0]

        def _fake_clock() -> float:
            return now[0]

        with tempfile.TemporaryDirectory() as td:
            _, _, env, rt_dir = _setup_fake_codex(Path(td), {"replies": ["ok"]})
            cfg = Config(asr=AsrConfig(provider="codex-cli", timeout_sec=60.0, max_retries=0))
            prov = create_asr_provider(cfg, env=env, runtime_dir=rt_dir)
            self.assertIsInstance(prov, CodexCliAudioProvider)
            prov.clock_fn = _fake_clock
            try:
                inspect_calls = [0]

                def _timed_inspect_wav_chunks(*args: object, **kwargs: object):
                    inspect_calls[0] += 1
                    if inspect_calls[0] == 1:
                        # Simulate initial inspect_wav_chunks() scan taking 2s before the failed MP3 attempt
                        now[0] += 2.0
                    return real_inspect_wav_chunks(*args, **kwargs)

                enc_calls = [0]

                def _slow_fail_mp3(_wav: bytes, **_kw: object) -> None:
                    enc_calls[0] += 1
                    if enc_calls[0] == 1:
                        # Initial 400s MP3 encode attempt stalls 15s then fails
                        now[0] += 15.0
                    return None

                sub_idx = [0]

                def _slow_sub_engine(_audio_data_url: str, **_kw: object) -> AsrResult:
                    sub_idx[0] += 1
                    now[0] += 12.0
                    return AsrResult(
                        text=f"part{sub_idx[0]}",
                        provider="codex-cli",
                        model="gpt-6.3-astra",
                        latency_ms=12000,
                        is_single_hop_refined=True,
                    )

                st = _Stage1State(t_total0=now[0])
                with mock.patch(
                    "agent_voice_input.daemon_pipeline.inspect_wav_chunks",
                    side_effect=_timed_inspect_wav_chunks,
                ), mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ), mock.patch(
                    "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                    side_effect=_slow_fail_mp3,
                ), mock.patch.object(
                    prov._engine, "transcribe_audio", side_effect=_slow_sub_engine
                ):
                    res, n_chunks, _ = _transcribe_wav_chunks(
                        wav_400s,
                        eff_asr=prov,
                        asr_ctx=AsrContext(mode="agent", session_key="codex:lat-400s"),
                        floor_dbfs=-50.0,
                        max_chunk_sec=None,
                        state_out=st,
                        clock_fn=_fake_clock,
                    )

                self.assertEqual(inspect_calls[0], 2)
                self.assertEqual(n_chunks, 3)
                # 2s initial inspect + 15s failed MP3 encode + 3 * 12s sub-chunks = 53s overall, while chunk_ms stays 12s each
                self.assertEqual(res.latency_ms, 53000)
                self.assertEqual(res.chunk_ms, (12000, 12000, 12000))
                self.assertEqual(st.asr_chunk_ms, (12000, 12000, 12000))

                # Verify diagnose flags ASR_SLOW (400s single-hop threshold is 48000ms; 36000ms would miss!)
                summ = build_pipeline_summary(
                    1,
                    PipelineResult(
                        ok=True,
                        seq_id=1,
                        final_text=res.text,
                        gate=AudioGateResult(
                            passed=True,
                            reason="ok",
                            wav_bytes=b"",
                            duration_sec=400.0,
                            voiced_sec=398.0,
                            rms_dbfs=-20.0,
                            gain_db=0.0,
                        ),
                        asr=res,
                        paste=PasteOutcome(pasted=True, clipboard=False, reason="pasted"),
                        asr_chunks=n_chunks,
                        asr_chunk_ms=st.asr_chunk_ms,
                    ),
                )
                self.assertEqual(summ["asr_ms"], 53000)
                self.assertEqual(summ["asr_chunk_ms"], [12000, 12000, 12000])
                self.assertIn("ASR_SLOW", diagnose_record_flags(summ, is_first_for_session=False))
            finally:
                prov.close()


class CodexCliAudioPolicyZeroRetryTests(unittest.TestCase):
    @staticmethod
    def _read_events(log_path: Path) -> list[dict[str, object]]:
        if not log_path.is_file():
            return []
        return [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_audio_turn_failed_policy_block_zero_retry_discards_worker_and_fresh_thread(self) -> None:
        wav = _make_wav_bytes(1.0)
        for case_name, err_obj in (
            (
                "http_400_content_policy",
                {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                    "message": "content_policy_violation: blocked",
                },
            ),
            (
                "invalid_prompt",
                {
                    "codexErrorInfo": {"other": {}},
                    "message": "invalid_prompt: violates our usage policies",
                },
            ),
        ):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                _bin, log_path, env, rt_dir = _setup_fake_codex(
                    td_path,
                    {
                        "async_turn_failed_errors": [err_obj, None],
                        "replies": ["unused", "恢复后的音频转写"],
                    },
                )
                cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=2))
                prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
                try:
                    with self.assertRaises(AsrError) as cm:
                        prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:audio-pol"))
                    self.assertIn("codex-cli blocked by policy", str(cm.exception))
                    self.assertIsNone(prov._engine._worker)
                    self.assertNotEqual(prov.runtime_status().state, "config_error")
                    self.assertNotEqual(prov.runtime_status().status_category, "config_error")
                    ev1 = self._read_events(log_path)
                    self.assertEqual(len([e for e in ev1 if e["event"] == "turn/start"]), 1)

                    res2 = prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:audio-pol"))
                    self.assertEqual(res2.text, "恢复后的音频转写")
                    ev2 = self._read_events(log_path)
                    self.assertEqual(len([e for e in ev2 if e["event"] == "spawn"]), 2)
                    self.assertEqual(len([e for e in ev2 if e["event"] == "thread/start"]), 2)
                    self.assertEqual(len([e for e in ev2 if e["event"] == "thread/resume"]), 0)
                finally:
                    prov.close()

    def test_audio_turn_start_rpc_policy_error_zero_retry_and_no_config_error(self) -> None:
        wav = _make_wav_bytes(1.0)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _bin, log_path, env, rt_dir = _setup_fake_codex(
                td_path,
                {
                    "turn_start_rpc_errors": [
                        {"code": -32600, "message": "HTTP 400: violates our usage policies"},
                        None,
                    ],
                    "replies": ["unused", "干净转写"],
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=2))
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                with self.assertRaises(AsrError) as cm:
                    prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:audio-rpc"))
                self.assertIn("codex-cli blocked by policy", str(cm.exception))
                self.assertIsNone(prov._engine._worker)
                self.assertNotEqual(prov.runtime_status().state, "config_error")
                self.assertNotEqual(prov.runtime_status().status_category, "config_error")
                self.assertEqual(len([e for e in self._read_events(log_path) if e["event"] == "turn/start"]), 1)
            finally:
                prov.close()

    def test_audio_phase_refusal_raises_asr_error_never_returns_empty_string(self) -> None:
        wav = _make_wav_bytes(1.0)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _bin, log_path, env, rt_dir = _setup_fake_codex(
                td_path,
                {
                    "refusal_replies": ["I cannot transcribe this.", None],
                    "replies": [None, "正常转写输出"],
                },
            )
            cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=2))
            prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
            try:
                with self.assertRaises(AsrError) as cm:
                    prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:audio-ref"))
                self.assertIn("codex-cli refused the turn", str(cm.exception))
                self.assertIsNone(prov._engine._worker)
                self.assertNotEqual(prov.runtime_status().state, "config_error")
                self.assertNotEqual(prov.runtime_status().status_category, "config_error")
                self.assertEqual(len([e for e in self._read_events(log_path) if e["event"] == "turn/start"]), 1)

                res2 = prov.transcribe(wav, context=AsrContext(mode="agent", session_key="codex:audio-ref"))
                self.assertEqual(res2.text, "正常转写输出")
                ev2 = self._read_events(log_path)
                self.assertEqual(len([e for e in ev2 if e["event"] == "spawn"]), 2)
                self.assertEqual(len([e for e in ev2 if e["event"] == "thread/resume"]), 0)
            finally:
                prov.close()

    def test_audio_unshadowed_rpc_error_notif_refusal_eof_and_completed_items_zero_retry(self) -> None:
        wav = _make_wav_bytes(1.0)
        cases = (
            (
                "rpc_other_with_policy_code",
                {
                    "turn_start_rpc_errors": [
                        {
                            "code": -32000,
                            "message": "Request failed",
                            "data": {"codexErrorInfo": "other", "code": "content_policy_violation"},
                        }
                    ],
                },
                "codex-cli blocked by policy",
            ),
            (
                "turn_failed_other_with_policy_code",
                {
                    "async_turn_failed_errors": [
                        {
                            "codexErrorInfo": "other",
                            "code": "content_policy_violation",
                            "message": "Request failed",
                        }
                    ],
                },
                "codex-cli blocked by policy",
            ),
            (
                "error_notification_policy",
                {
                    "error_notifications": [
                        {
                            "codexErrorInfo": "other",
                            "code": "content_policy_violation",
                            "message": "Blocked",
                        }
                    ],
                    "replies": [None],
                },
                "codex-cli blocked by policy",
            ),
            (
                "refusal_then_eof",
                {
                    "refusal_replies": ["Refused"],
                    "eof_after_refusal_on_turn": 1,
                    "replies": [None],
                },
                "codex-cli refused the turn",
            ),
            (
                "completed_items_refusal",
                {
                    "replies": [None],
                    "completed_turn_items_by_turn": {
                        "1": [{"type": "agentMessage", "phase": "refusal", "text": "Refused"}]
                    },
                },
                "codex-cli refused the turn",
            ),
        )
        for label, fake_cfg, exp_substr in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                _bin, log_path, env, rt_dir = _setup_fake_codex(td_path, fake_cfg)
                cfg = Config(asr=AsrConfig(provider="codex-cli", max_retries=2))
                prov = CodexCliAudioProvider(cfg, resolve_credentials(cfg, env), env=env, runtime_dir=rt_dir)
                try:
                    with self.assertRaises(AsrError) as cm:
                        prov.transcribe(wav, context=AsrContext(mode="agent", session_key=f"codex:{label}"))
                    self.assertIn(exp_substr, str(cm.exception))
                    self.assertEqual(cm.exception.retry_kind, "never")
                    self.assertIsNone(prov._engine._worker)
                    self.assertEqual(
                        len([e for e in self._read_events(log_path) if e["event"] == "turn/start"]),
                        1,
                    )
                finally:
                    prov.close()


if __name__ == "__main__":
    unittest.main()
