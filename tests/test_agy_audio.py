"""Offline unit tests for explicit opt-in ``[asr] provider = 'agy'`` native audio single-hop."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import textwrap
import threading
import time
from typing import Mapping, Sequence
import unittest
from unittest.mock import patch
import wave

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input import _os_compat, cli, cli_common, cli_doctor, cli_ping, cli_run, cli_setup, hud  # noqa: E402
from agent_voice_input.asr_base import AsrError, AsrRechunkRequiredError, effective_single_hop_timeout_sec  # noqa: E402
from agent_voice_input.asr_providers import (  # noqa: E402
    AGY_ASR_MAX_CHUNK_SEC,
    AgyAudioProvider,
    create_asr_provider,
)
from agent_voice_input.audio_proc import AudioError, SINGLE_HOP_MAX_CHUNK_SEC, list_failed_audios, pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.cancel import CancelToken, OperationCancelled  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    ASR_AUTO_PRIORITY,
    DEFAULT_ASR_EFFORTS,
    DEFAULT_ASR_MODELS,
    DEFAULT_REFINER_MODELS,
    VALID_ASR_PROVIDERS,
    AsrConfig,
    Config,
    ConfigError,
    GeneralHistoryConfig,
    RefinerConfig,
    _validate_config,
    explain_pipeline_selection,
    inspect_local_cli_refiner_unsafe_error,
    is_allowed_agy_audio_model,
    load_config,
    resolve_app_home_dir,
    resolve_asr_api,
    resolve_credentials,
    resolve_oauth_auth_dir,
    select_asr_provider,
)
from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance  # noqa: E402
from agent_voice_input.daemon_pipeline import _transcribe_wav_chunks, run_pipeline_once  # noqa: E402
from agent_voice_input.general_history import GeneralHistoryStore  # noqa: E402
from agent_voice_input.hotwords import resolve_personal_hotwords_path  # noqa: E402
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION  # noqa: E402
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner_agy import (  # noqa: E402
    _AGY_AUDIO_MAX_CUMULATIVE_SEC,
    _AGY_AUDIO_MAX_TURNS,
    _AGY_AUDIO_SESSION_IDLE_TTL_SEC,
    _AGY_AUDIO_UPLOADED_DIR_NAME,
    _AGY_FILTER_NOTICE,
    _AGY_ISO_APP_DIR_NAME,
    _AGY_MAX_PROMPT_BYTES,
    AgyRefiner,
    _AgyRpcError,
    _agy_fit_audio_text_blocks,
    _agy_match_audio_model,
    _agy_supports_prompt_audio,
    _clean_uploaded_audio_files,
)
from agent_voice_input._remote_probe import (  # noqa: E402
    PRIOR_SESSION_PREFIX,
    PRIOR_SESSION_SUFFIX,
    SESSION_REF_SUFFIX,
)
from agent_voice_input.refiner_core import NoopRefiner, _SESSION_REF_PREFIX  # noqa: E402
from agent_voice_input.transcribe import transcribe_audio  # noqa: E402
from tests._win_test_helpers import harden_private_path, win_base_subproc_env, write_fake_python_cli  # noqa: E402


def _make_wav_bytes(duration_sec: float = 0.25, sample_rate: int = 16000, amp: int = 1800) -> bytes:
    n_samples = max(160, int(round(duration_sec * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", amp) * n_samples)
    return buf.getvalue()


FAKE_AUDIO_AGY_SCRIPT = textwrap.dedent(
    """\
    import base64
    import json
    import os
    import sys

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
        return {{"spawns": 0, "sessions": 0, "prompts": 0}}

    def _save_state(st):
        tmp = STATE_PATH + "." + str(os.getpid()) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        os.replace(tmp, STATE_PATH)

    def _send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    cfg = _load_cfg()
    st = _load_state()
    st["spawns"] = st.get("spawns", 0) + 1
    spawn_idx = st["spawns"]
    _save_state(st)

    iso_gemini_dir = ""
    iso_app_name = ""
    for i, arg in enumerate(sys.argv[1:]):
        if arg == "--gemini-dir" and i + 2 < len(sys.argv):
            iso_gemini_dir = sys.argv[i + 2]
        elif arg == "--app-data-dir" and i + 2 < len(sys.argv):
            iso_app_name = sys.argv[i + 2]
    iso_app_dir = os.path.join(iso_gemini_dir, iso_app_name) if (iso_gemini_dir and iso_app_name) else ""

    _log({{"event": "spawn", "spawn_idx": spawn_idx, "argv": sys.argv[1:], "iso_app_dir": iso_app_dir}})

    if cfg.get("unknown_iso_flag"):
        sys.stderr.write("Error: unknown flag: --gemini-dir\\n")
        sys.stderr.flush()
        sys.exit(2)

    raw_models = cfg.get("models", ["gemini-helium", "gemini-4-hydrogen", "gemini-4-carbon"])
    initial_model = str(cfg.get("initial_model") or (raw_models[0] if raw_models else "gemini-helium"))
    model_options = [{{"value": m, "name": m}} for m in raw_models]
    tl_options = [
        {{"value": "low", "name": "Low"}},
        {{"value": "medium", "name": "Medium"}},
        {{"value": "high", "name": "High"}},
    ]
    sessions_cfg = {{}}

    def _cfg_opts(sid):
        cur_m, cur_tl = sessions_cfg.get(sid, (initial_model, "high"))
        return [
            {{"id": "model", "currentValue": cur_m, "options": model_options}},
            {{"id": "thought_level", "currentValue": cur_tl, "options": tl_options}},
        ]

    def _maybe_send_permission(stage_name, sid_val, active_cfg):
        if active_cfg.get("permission_stage") != stage_name:
            return False
        only_spawn = active_cfg.get("permission_only_spawn_idx")
        if only_spawn is not None and spawn_idx != only_spawn:
            return False
        _send({{
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "session/request_permission",
            "params": {{
                "sessionId": sid_val,
                "options": [{{"optionId": "reject-once", "kind": "reject_once"}}],
            }},
        }})
        reply_line = sys.stdin.readline()
        _log({{
            "event": "permission_reply",
            "stage": stage_name,
            "received": bool(reply_line.strip()),
            "raw": reply_line.strip()[:200],
        }})
        if active_cfg.get("permission_hang_after_reject"):
            # Block until EOF/termination to verify client fail-fasts immediately.
            while sys.stdin.readline():
                pass
            return True
        return False

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {{}}
        cfg = _load_cfg()

        if method == "initialize":
            agent_caps = {{
                "sessionCapabilities": {{"resume": {{}}, "list": {{}}}},
                "_meta": {{"antigravity": {{"systemPrompt": {{"append": bool(cfg.get("supports_sys_append", True))}}}}}},
            }}
            if cfg.get("supports_close", True):
                agent_caps["sessionCapabilities"]["close"] = {{}}
            audio_cap = cfg.get("prompt_audio_cap", True)
            if audio_cap != "__omit__":
                agent_caps["promptCapabilities"] = {{"audio": audio_cap}}
            _log({{"event": "rpc", "method": "initialize", "spawn_idx": spawn_idx}})
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1, "agentCapabilities": agent_caps}}}})
            continue

        if method == "session/list":
            _log({{"event": "rpc", "method": "session/list", "spawn_idx": spawn_idx}})
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessions": []}}}})
            continue

        if method == "session/new":
            st = _load_state()
            st["sessions"] = st.get("sessions", 0) + 1
            sid = f"sess-{{st['sessions']}}"
            _save_state(st)
            sessions_cfg[sid] = (initial_model, "high")
            meta = params.get("_meta") or {{}}
            ag_meta = meta.get("antigravity") or {{}}
            sys_app = (ag_meta.get("systemPrompt") or {{}}).get("append", "")
            _log({{
                "event": "rpc",
                "method": "session/new",
                "spawn_idx": spawn_idx,
                "sid": sid,
                "has_sys_append": bool(sys_app),
                "sys_append_len": len(sys_app),
                "sys_append_preview": sys_app[:160],
            }})
            if _maybe_send_permission("session/new", sid, cfg):
                break
            if "new_session_override" in cfg:
                ov = cfg["new_session_override"]
                if ov == "__omit__":
                    _send({{"jsonrpc": "2.0", "id": mid}})
                else:
                    _send({{"jsonrpc": "2.0", "id": mid, "result": ov}})
                continue
            if iso_app_dir:
                os.makedirs(os.path.join(iso_app_dir, "brain", sid, ".user_uploaded"), exist_ok=True)
                os.makedirs(os.path.join(iso_app_dir, "conversations"), exist_ok=True)
                with open(os.path.join(iso_app_dir, "conversations", f"{{sid}}.pb"), "wb") as fh:
                    fh.write(b"fake-conv")
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": sid, "configOptions": _cfg_opts(sid)}}}})
            continue

        if method == "session/resume":
            sid = str(params.get("sessionId") or "")
            _log({{"event": "rpc", "method": "session/resume", "spawn_idx": spawn_idx, "sid": sid}})
            if cfg.get("resume_miss"):
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32602, "message": "session not found"}}}})
                continue
            if sid not in sessions_cfg:
                sessions_cfg[sid] = (initial_model, "high")
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": sid, "configOptions": _cfg_opts(sid)}}}})
            continue

        if method == "session/set_config_option":
            sid = str(params.get("sessionId") or "")
            cid = str(params.get("configId") or "")
            val = str(params.get("value") or "")
            _log({{"event": "rpc", "method": "session/set_config_option", "sid": sid, "configId": cid, "value": val}})
            if _maybe_send_permission("session/set_config_option", sid, cfg):
                break
            if "set_config_result_override" in cfg:
                ov = cfg["set_config_result_override"]
                if ov == "__omit__":
                    _send({{"jsonrpc": "2.0", "id": mid}})
                else:
                    _send({{"jsonrpc": "2.0", "id": mid, "result": ov}})
                continue
            cur_m, cur_tl = sessions_cfg.get(sid, (initial_model, "high"))
            if cid == "model":
                cur_m = val
            elif cid == "thought_level":
                cur_tl = val
            sessions_cfg[sid] = (cur_m, cur_tl)
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"configOptions": _cfg_opts(sid)}}}})
            continue

        if method == "session/close":
            sid = str(params.get("sessionId") or "")
            _log({{"event": "rpc", "method": "session/close", "spawn_idx": spawn_idx, "sid": sid}})
            if cfg.get("close_error"):
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32603, "message": "close failed"}}}})
                continue
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
            continue

        if method == "session/prompt":
            st = _load_state()
            st["prompts"] = st.get("prompts", 0) + 1
            p_idx = st["prompts"]
            _save_state(st)
            sid = str(params.get("sessionId") or "")
            items = params.get("prompt") or []
            compact_items = []
            audio_mime = ""
            audio_b64_len = 0
            for it in items:
                if not isinstance(it, dict):
                    continue
                if it.get("type") == "audio":
                    audio_mime = str(it.get("mimeType") or "")
                    data_str = str(it.get("data") or "")
                    audio_b64_len = len(data_str)
                    # Verify raw base64 decodes cleanly (no data: prefix).
                    decoded_len = len(base64.b64decode(data_str.encode("ascii")))
                    compact_items.append({{"type": "audio", "mimeType": audio_mime, "b64_len": audio_b64_len, "decoded_len": decoded_len}})
                else:
                    txt = str(it.get("text") or "")
                    compact_items.append({{"type": "text", "text": txt[:400], "utf8_bytes": len(txt.encode("utf-8"))}})

            uploaded_dir = os.path.join(iso_app_dir, "brain", sid, ".user_uploaded") if (iso_app_dir and sid) else ""
            if uploaded_dir and cfg.get("write_uploaded_file", True):
                os.makedirs(uploaded_dir, exist_ok=True)
                ext = "mp3" if "mpeg" in audio_mime else "wav"
                with open(os.path.join(uploaded_dir, f"turn_{{p_idx}}.{{ext}}"), "wb") as fh:
                    fh.write(b"fake-audio-payload")
                if cfg.get("write_extra_uploaded_subdir") == p_idx:
                    os.makedirs(os.path.join(uploaded_dir, "unexpected_dir"), exist_ok=True)

            _log({{
                "event": "rpc",
                "method": "session/prompt",
                "spawn_idx": spawn_idx,
                "prompt_idx": p_idx,
                "sid": sid,
                "items": compact_items,
                "uploaded_dir": uploaded_dir,
            }})

            p_cfg = dict(cfg)
            per_ov = cfg.get("per_prompt_overrides")
            if isinstance(per_ov, dict) and str(p_idx) in per_ov:
                p_cfg.update(per_ov[str(p_idx)])

            block_marker = p_cfg.get("prompt_block_marker_path")
            if block_marker:
                tmp_marker = block_marker + "." + str(os.getpid()) + ".tmp"
                with open(tmp_marker, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({{"sid": sid, "prompt_idx": p_idx, "uploaded_dir": uploaded_dir}}))
                    fh.flush()
                os.replace(tmp_marker, block_marker)
                while sys.stdin.readline():
                    pass
                break

            if _maybe_send_permission("session/prompt", sid, p_cfg):
                break

            if "prompt_error_override" in p_cfg:
                _send({{"jsonrpc": "2.0", "id": mid, "error": p_cfg["prompt_error_override"]}})
                continue

            if p_cfg.get("auth_error"):
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32000, "message": "Authentication required"}}}})
                continue

            if p_cfg.get("transient_error_once") and p_idx == 1:
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32001, "message": "upstream 503"}}}})
                continue

            if p_cfg.get("always_rpc_error"):
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32001, "message": "upstream error"}}}})
                continue

            if p_cfg.get("emit_tool_call"):
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "tool_call", "name": "bash"}}}},
                }})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue

            if p_cfg.get("emit_tool_call_update"):
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "tool_call_update"}}}},
                }})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue

            if p_cfg.get("emit_permission_request"):
                _send({{
                    "jsonrpc": "2.0",
                    "id": 9001,
                    "method": "session/request_permission",
                    "params": {{"options": [{{"optionId": "reject-once", "kind": "reject_once"}}]}},
                }})
                _ = sys.stdin.readline()
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue

            if p_cfg.get("stop_reason") == "refusal":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "refusal"}}}})
                continue

            if p_cfg.get("safety_filter"):
                _send({{
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {{"code": -32001, "message": "blocked by SAFETY filter", "data": {{"finishReason": "SAFETY"}}}},
                }})
                continue

            replies = p_cfg.get("replies")
            if isinstance(replies, list) and p_idx - 1 < len(replies):
                reply_text = str(replies[p_idx - 1])
            elif "reply_text" in p_cfg:
                reply_text = str(p_cfg["reply_text"])
            else:
                reply_text = f"audio-reply-{{p_idx}}"

            if reply_text:
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{
                        "sessionId": sid,
                        "update": {{
                            "sessionUpdate": "agent_message_chunk",
                            "content": {{"type": "text", "text": reply_text}},
                        }},
                    }},
                }})
            if "prompt_result_override" in p_cfg:
                ov = p_cfg["prompt_result_override"]
                if ov == "__omit__":
                    _send({{"jsonrpc": "2.0", "id": mid}})
                else:
                    _send({{"jsonrpc": "2.0", "id": mid, "result": ov}})
                continue
            _send({{
                "jsonrpc": "2.0",
                "id": mid,
                "result": {{
                    "stopReason": p_cfg.get("stop_reason", "end_turn"),
                    "usage": {{"inputTokens": 120, "cachedReadTokens": 80 if p_idx > 1 else 0, "outputTokens": 15}},
                }},
            }})
            continue

        _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32601, "message": f"unknown method {{method}}"}}}})
    """
)


def _make_isolated_env(
    root: Path,
    *,
    agy_bin: Path | None = None,
    runtime_dir: Path | None = None,
    app_home: Path | None = None,
    path_dirs: Sequence[Path] = (),
) -> dict[str, str]:
    """Build a strictly hermetic cross-platform test env isolated from host app data and PATH."""
    home_dir = root / "home"
    localappdata = root / "localappdata"
    appdata = root / "appdata"
    eff_app_home = app_home if app_home is not None else (root / "app-home")
    eff_rt = runtime_dir if runtime_dir is not None else (root / "runtime")
    empty_bin = root / "isolated-bin"
    for d in (home_dir, localappdata, appdata, eff_rt, empty_bin):
        d.mkdir(parents=True, exist_ok=True)
    env = dict(win_base_subproc_env())
    # Never inherit host PATH (blocks unintended host codex/agy discovery in init/doctor/subprocs).
    env["PATH"] = (
        os.pathsep.join(str(p) for p in path_dirs) if path_dirs else str(empty_bin)
    )
    env["AGENT_VOICE_INPUT_HOME"] = str(eff_app_home)
    env["AGENT_VOICE_INPUT_RUNTIME_DIR"] = str(eff_rt)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["LOCALAPPDATA"] = str(localappdata)
    env["APPDATA"] = str(appdata)
    if agy_bin is not None:
        env["AGY_BIN"] = str(agy_bin)
    return env


def _assert_env_hermetic(tc: unittest.TestCase, root: Path, env: Mapping[str, str]) -> None:
    """Assert app home, personal hotwords, and OAuth auth dirs all resolve inside ``root``."""
    resolved_root = root.resolve()
    app_dir = resolve_app_home_dir(env)
    hw_path = resolve_personal_hotwords_path(env)
    auth_dir = resolve_oauth_auth_dir(env)
    tc.assertIsNotNone(app_dir)
    tc.assertIsNotNone(auth_dir)
    assert app_dir is not None and auth_dir is not None
    tc.assertTrue(app_dir.resolve().is_relative_to(resolved_root), f"app_dir escaped root: {app_dir}")
    tc.assertTrue(hw_path.resolve().is_relative_to(resolved_root), f"hotwords escaped root: {hw_path}")
    tc.assertTrue(auth_dir.resolve().is_relative_to(resolved_root), f"auth_dir escaped root: {auth_dir}")


class _FakeAgyHarness:
    """Self-contained cross-platform fake ``agy`` CLI fixture."""

    def __init__(self, tmpdir: Path, initial_cfg: dict | None = None) -> None:
        self.tmpdir = tmpdir
        self.cfg_path = tmpdir / "fake_agy_cfg.json"
        self.log_path = tmpdir / "fake_agy_log.jsonl"
        self.state_path = tmpdir / "fake_agy_state.json"
        self.runtime_dir = tmpdir / "runtime"
        self.app_home = tmpdir / "app-home"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.set_cfg(initial_cfg or {})
        script = FAKE_AUDIO_AGY_SCRIPT.format(
            cfg_path=str(self.cfg_path),
            log_path=str(self.log_path),
            state_path=str(self.state_path),
        )
        self.bin_path = write_fake_python_cli(tmpdir / "fake-bin", "agy", script)
        self.env: dict[str, str] = _make_isolated_env(
            tmpdir,
            agy_bin=self.bin_path,
            runtime_dir=self.runtime_dir,
            app_home=self.app_home,
        )

    def set_cfg(self, data: dict) -> None:
        self.cfg_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def events(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        out: list[dict] = []
        for ln in self.log_path.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln:
                out.append(json.loads(ln))
        return out

    def rpc_events(self, method: str | None = None) -> list[dict]:
        evs = [e for e in self.events() if e.get("event") == "rpc"]
        if method is not None:
            evs = [e for e in evs if e.get("method") == method]
        return evs

    def spawns(self) -> list[dict]:
        return [e for e in self.events() if e.get("event") == "spawn"]


class TestAgyAudioConfig(unittest.TestCase):
    def test_explicit_opt_in_defaults_and_auto_exclusion(self) -> None:
        self.assertIn("agy", VALID_ASR_PROVIDERS)
        self.assertNotIn("agy", ASR_AUTO_PRIORITY)
        self.assertEqual(DEFAULT_ASR_MODELS["agy"], "gemini-helium")
        self.assertEqual(DEFAULT_ASR_EFFORTS["agy"], "low")
        # Stage 2 refiner default must remain gemini-4-hydrogen.
        self.assertEqual(DEFAULT_REFINER_MODELS["agy"], "gemini-4-hydrogen")

        cfg = Config(asr=AsrConfig(provider="auto"), refiner=RefinerConfig(provider="auto"))
        creds = resolve_credentials(cfg, env={})
        self.assertNotEqual(select_asr_provider(cfg, creds), "agy")

        cfg_agy = Config(asr=AsrConfig(provider="agy"))
        self.assertEqual(select_asr_provider(cfg_agy, creds), "agy")
        self.assertEqual(cfg_agy.asr.effective_model("agy"), "gemini-helium")
        self.assertEqual(cfg_agy.asr.effective_effort("agy"), "low")
        self.assertEqual(resolve_asr_api("agy", "gemini-helium", "auto", ""), "agy-acp")
        with self.assertRaises(ConfigError):
            resolve_asr_api("agy", "gemini-helium", "chat-completions", "")
        with self.assertRaises(ConfigError):
            resolve_asr_api("agy", "gemini-helium", "audio-transcriptions", "")

    def test_model_allowlist_and_claude_orchestrator_hard_reject(self) -> None:
        for ok_model in ("", "   ", "gemini-helium", "gemini-4-hydrogen", "gemini-3.7-flash", "GEMINI-HELIUM-LOW"):
            self.assertTrue(is_allowed_agy_audio_model(ok_model), ok_model)
            _validate_config(Config(asr=AsrConfig(provider="agy", model=ok_model)))

        for bad_model in (
            "claude-opus-4-6",
            "claude-sonnet-4-6",
            "gemini-claude-hybrid",
            "opus-4",
            "sonnet-4",
            "orchestrator-neon",
            "gemini-orchestrator",
            "gpt-6.3-astra",
            "qwen3-asr-flash",
        ):
            self.assertFalse(is_allowed_agy_audio_model(bad_model), bad_model)
            with self.assertRaises(ConfigError, msg=bad_model):
                _validate_config(Config(asr=AsrConfig(provider="agy", model=bad_model)))
            with self.assertRaises(ConfigError, msg=bad_model):
                AgyAudioProvider(Config(asr=AsrConfig(provider="agy", model=bad_model)), resolve_credentials(Config(), env={}))

    def test_disallowed_fields_on_agy_asr(self) -> None:
        creds = resolve_credentials(Config(), env={})
        for bad_cfg in (
            Config(asr=AsrConfig(provider="agy", base_url="https://example.com")),
            Config(asr=AsrConfig(provider="agy", api_key_env="MY_KEY")),
            Config(asr=AsrConfig(provider="agy", api="chat-completions")),
            Config(asr=AsrConfig(provider="agy"), refiner=RefinerConfig(force_on_single_hop=True)),
        ):
            with self.assertRaises(ConfigError):
                _validate_config(bad_cfg)
            if bad_cfg.asr.api == "auto":
                with self.assertRaises(ConfigError):
                    AgyAudioProvider(bad_cfg, creds)

    def test_load_config_toml_zero_new_keys_and_explain_pipeline_selection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-agy-cfg-") as td:
            root = Path(td)
            toml_path = root / "config.toml"
            toml_path.write_text('[asr]\nprovider = "agy"\n', encoding="utf-8")
            base_env = _make_isolated_env(root)
            _assert_env_hermetic(self, root, base_env)
            cfg, _ = load_config(config_path=toml_path, env=base_env)
            self.assertEqual(cfg.asr.provider, "agy")
            self.assertEqual(cfg.asr.effective_model("agy"), "gemini-helium")

            harness = _FakeAgyHarness(root)
            _assert_env_hermetic(self, root, harness.env)
            creds = resolve_credentials(cfg, env=harness.env)
            st_ok = explain_pipeline_selection(cfg, creds, env=harness.env)
            self.assertEqual(st_ok["asr"]["provider"], "agy")
            self.assertEqual(st_ok["asr"]["api"], "agy-acp")
            self.assertTrue(st_ok["asr"]["single_hop"])
            self.assertTrue(st_ok["asr"]["ready"])
            self.assertTrue(st_ok["refiner"]["bypassed"])
            self.assertEqual(st_ok["refiner"]["provider"], "off")
            self.assertIn("explicit asr.provider=agy", st_ok["asr"]["reason"])
            self.assertIsNone(inspect_local_cli_refiner_unsafe_error(cfg, harness.env))

            # Missing agy binary (strictly isolated env)
            env_missing = _make_isolated_env(root)
            _assert_env_hermetic(self, root, env_missing)
            with patch("agent_voice_input.config.inspect_agy_bin", return_value=(None, "")):
                st_miss = explain_pipeline_selection(cfg, creds, env=env_missing)
            self.assertFalse(st_miss["asr"]["ready"])
            self.assertIn("not found", st_miss["asr"]["reason"])

            # Unsafe AGY_BIN (cross-platform mock matching Windows BatBadBut / unsafe entry)
            env_unsafe = {**_make_isolated_env(root), "AGY_BIN": "relative/agy"}
            _assert_env_hermetic(self, root, env_unsafe)
            with patch(
                "agent_voice_input.config.inspect_agy_bin",
                return_value=(None, "relative AGY_BIN path not allowed"),
            ):
                unsafe_hit = inspect_local_cli_refiner_unsafe_error(cfg, env_unsafe)
                self.assertIsNotNone(unsafe_hit)
                assert unsafe_hit is not None
                self.assertEqual(unsafe_hit[0], "agy")
                self.assertEqual(unsafe_hit[1], "AGY_BIN")
                st_unsafe = explain_pipeline_selection(cfg, creds, env=env_unsafe)
            self.assertFalse(st_unsafe["asr"]["ready"])
            self.assertIn("AGY_BIN", st_unsafe["asr"]["reason"])


class TestAgyAudioHud(unittest.TestCase):
    def test_hud_upgrade_model_auth_and_single_hop_capsule(self) -> None:
        self.assertEqual(
            hud.format_asr_error_hud_text("agy CLI does not support ACP native audio; upgrade to agy >= 1.6.7", lang="zh"),
            "✕ 需升级 agy CLI",
        )
        self.assertEqual(
            hud.format_asr_error_hud_text("agy CLI does not support ACP native audio; upgrade to agy >= 1.6.7", lang="en"),
            "✕ upgrade agy CLI",
        )
        for msg in (
            "unknown agy audio model 'gemini-99'",
            "unsupported agy audio model 'claude-opus-4-6'",
            "agy default audio models ('gemini-helium', 'gemini-4-hydrogen') unavailable",
        ):
            self.assertEqual(hud.format_asr_error_hud_text(msg, lang="en"), "✕ ASR model unavailable")
        self.assertEqual(
            hud.format_asr_error_hud_text("agy authentication required (code=-32000; run 'agy login')", lang="en"),
            "✕ ASR auth failed",
        )
        self.assertEqual(
            hud.format_asr_error_hud_text("agy CLI not found in PATH", lang="en"),
            "✕ CLI not found",
        )
        main_hud = hud.derive_main_hud(
            visible_bg_stage="recognizing",
            visible_bg_count=1,
            single_hop_hud_text=hud.format_single_hop_hud_text("en"),
        )
        self.assertEqual(main_hud.state, "refining")
        self.assertIn("Refining audio", main_hud.text)


class TestAgyAudioPureHelpers(unittest.TestCase):
    def test_prompt_audio_capability_strict_bool(self) -> None:
        self.assertTrue(_agy_supports_prompt_audio({"agentCapabilities": {"promptCapabilities": {"audio": True}}}))
        self.assertTrue(_agy_supports_prompt_audio({"agentCapabilities": {"prompt_capabilities": {"audio": True}}}))
        for bad in (
            {},
            {"agentCapabilities": {}},
            {"agentCapabilities": {"promptCapabilities": {}}},
            {"agentCapabilities": {"promptCapabilities": {"audio": False}}},
            {"agentCapabilities": {"promptCapabilities": {"audio": "true"}}},
            {"agentCapabilities": {"promptCapabilities": {"audio": 1}}},
        ):
            self.assertFalse(_agy_supports_prompt_audio(bad), repr(bad))

    def test_audio_model_matcher_policy(self) -> None:
        # Implicit prefers gemini-helium, then gemini-4-hydrogen, never neon/claude/orchestrator.
        self.assertEqual(
            _agy_match_audio_model("gemini-helium", ["gemini-4-hydrogen", "gemini-helium"], model_explicit=False),
            ("gemini-helium", None),
        )
        self.assertEqual(
            _agy_match_audio_model("gemini-helium", ["gemini-4-carbon", "gemini-4-hydrogen"], model_explicit=False),
            ("gemini-4-hydrogen", None),
        )
        with self.assertRaises(_AgyRpcError) as ctx:
            _agy_match_audio_model("gemini-helium", ["gemini-4-neon", "claude-opus-4-6"], model_explicit=False)
        self.assertEqual(ctx.exception.source, "config")

        # Explicit gemini model exact & effort-suffix match.
        self.assertEqual(
            _agy_match_audio_model("gemini-3.7-flash", ["gemini-helium", "gemini-3.7-flash"], model_explicit=True),
            ("gemini-3.7-flash", None),
        )
        self.assertEqual(
            _agy_match_audio_model("gemini-helium-low", ["gemini-helium", "gemini-4-hydrogen"], model_explicit=True),
            ("gemini-helium", "low"),
        )
        # Explicit unknown gemini model fails closed.
        with self.assertRaises(_AgyRpcError) as ctx_unk:
            _agy_match_audio_model("gemini-99-flash", ["gemini-helium"], model_explicit=True)
        self.assertEqual(ctx_unk.exception.source, "config")

        # Explicit Claude / Orchestrator / non-Gemini fails closed even if listed in available_models.
        for bad in ("claude-opus-4-6", "claude-sonnet-4-6", "orchestrator-neon", "gpt-6.3-astra"):
            with self.assertRaises(_AgyRpcError) as ctx_bad:
                _agy_match_audio_model(bad, [bad, "gemini-helium"], model_explicit=True)
            self.assertEqual(ctx_bad.exception.source, "config")

    def test_audio_text_only_byte_guard(self) -> None:
        vocab = '<vocabulary_hints read_only="true">\nKestrelDB\n</vocabulary_hints>'
        big_hist = (
            '<session_reference_log read_only="true">\n'
            + ("[Speaker] " + ("hello world " * 40) + "\n\n") * 400
            + "</session_reference_log>"
        )
        reminder = "<task_reminder>Transcribe cleanly.</task_reminder>"
        leading, kept_vocab, kept_prior, trimmed, static_trimmed = _agy_fit_audio_text_blocks(
            [vocab, big_hist],
            [],
            "git status: clean",
            reminder,
            max_bytes=12_000,
        )
        self.assertTrue(kept_vocab)
        self.assertFalse(kept_prior)
        self.assertTrue(trimmed)
        self.assertTrue(static_trimmed)
        self.assertLessEqual(len(leading.encode("utf-8")) + len(reminder.encode("utf-8")), 12_000)

        with self.assertRaises(_AgyRpcError) as ctx_ovf:
            _agy_fit_audio_text_blocks([], [], "", "x" * 200, max_bytes=100)
        self.assertEqual(ctx_ovf.exception.source, "payload_too_large")

    def test_clean_uploaded_audio_files_nofollow_and_failure_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-agy-clean-") as td:
            iso_root = Path(td) / "iso1"
            iso_app = iso_root / _AGY_ISO_APP_DIR_NAME
            up_dir = iso_app / "brain" / "sess-1" / _AGY_AUDIO_UPLOADED_DIR_NAME
            up_dir.mkdir(parents=True)
            f_mp3 = up_dir / "a.mp3"
            f_wav = up_dir / "b.wav"
            f_mp3.write_bytes(b"mp3")
            f_wav.write_bytes(b"wav")

            self.assertTrue(_clean_uploaded_audio_files(iso_root, "sess-1"))
            self.assertTrue(up_dir.is_dir())
            self.assertFalse(f_mp3.exists())
            self.assertFalse(f_wav.exists())

            # Absent brain/<sid>/.user_uploaded is clean.
            self.assertTrue(_clean_uploaded_audio_files(iso_root, "sess-absent"))

            # Invalid sid or missing iso_root fails closed.
            self.assertFalse(_clean_uploaded_audio_files(None, "sess-1"))
            self.assertFalse(_clean_uploaded_audio_files(iso_root, "../escape"))

            # Unexpected subdirectory inside .user_uploaded fails closed.
            sub = up_dir / "nested"
            sub.mkdir()
            self.assertFalse(_clean_uploaded_audio_files(iso_root, "sess-1"))
            sub.rmdir()

            # Cross-platform reparse/symlink check on parent chain.
            with patch.object(_os_compat, "is_reparse_link", return_value=True):
                self.assertFalse(_clean_uploaded_audio_files(iso_root, "sess-1"))

            # Cross-platform reparse/symlink check on entry inside .user_uploaded.
            f_sym_sim = up_dir / "simlink.mp3"
            f_sym_sim.write_bytes(b"x")
            real_is_reparse = _os_compat.is_reparse_link
            calls = [0]

            def _reparse_on_child(st_obj: os.stat_result) -> bool:
                calls[0] += 1
                # First 5 lstat checks are iso_root, avi-iso, brain, sess-1, .user_uploaded (x2 for brain/sid/up)
                # Return True specifically when checking a regular file entry.
                import stat as _stat
                if _stat.S_ISREG(st_obj.st_mode):
                    return True
                return real_is_reparse(st_obj)

            with patch.object(_os_compat, "is_reparse_link", side_effect=_reparse_on_child):
                self.assertFalse(_clean_uploaded_audio_files(iso_root, "sess-1"))
            self.assertTrue(f_sym_sim.exists())
            f_sym_sim.unlink()

            # PermissionError on unlink fails closed while still deleting sibling regular files.
            f_bad = up_dir / "a_locked.mp3"
            f_good = up_dir / "b_ok.wav"
            f_bad.write_bytes(b"locked")
            f_good.write_bytes(b"ok")
            real_unlink = _os_compat.safe_unlink_nofollow

            def _fail_one(p: Path) -> bool:
                if p.name == "a_locked.mp3":
                    raise PermissionError("denied")
                return real_unlink(p)

            with patch.object(_os_compat, "safe_unlink_nofollow", side_effect=_fail_one):
                self.assertFalse(_clean_uploaded_audio_files(iso_root, "sess-1"))
            self.assertTrue(f_bad.exists())
            self.assertFalse(f_good.exists())
            f_bad.unlink()

            # Extra real POSIX symlink verification (no skipTest on Windows).
            if os.name == "posix":
                outside = Path(td) / "outside_secret.txt"
                outside.write_text("secret", encoding="utf-8")
                link_file = up_dir / "evil.mp3"
                os.symlink(outside, link_file)
                self.assertFalse(_clean_uploaded_audio_files(iso_root, "sess-1"))
                self.assertTrue(outside.exists())
                link_file.unlink()


class TestAgyAudioEndToEnd(unittest.TestCase):
    def _make_provider(
        self,
        harness: _FakeAgyHarness,
        *,
        model: str = "",
        effort: str = "",
        max_retries: int = 2,
        timeout_sec: float = 30.0,
        fast: bool = False,
        general_history: GeneralHistoryConfig | None = None,
        clock_fn=None,
    ) -> AgyAudioProvider:
        cfg = Config(
            asr=AsrConfig(
                provider="agy",
                model=model,
                effort=effort,
                max_retries=max_retries,
                timeout_sec=timeout_sec,
            ),
            refiner=RefinerConfig(
                fast=fast,
                general_history=general_history or GeneralHistoryConfig(),
            ),
        )
        creds = resolve_credentials(cfg, env=harness.env)
        kwargs = {}
        if clock_fn is not None:
            kwargs["clock_fn"] = clock_fn
        prov = create_asr_provider(
            cfg,
            creds,
            env=harness.env,
            runtime_dir=harness.runtime_dir,
            **kwargs,
        )
        self.assertIsInstance(prov, AgyAudioProvider)
        assert isinstance(prov, AgyAudioProvider)
        return prov

    def test_initialize_prompt_audio_capability_and_legacy_flags_fail_closed(self) -> None:
        wav = _make_wav_bytes(0.3)
        for bad_cap in (False, "__omit__", "true", 1):
            with tempfile.TemporaryDirectory(prefix="avi-agy-cap-") as td:
                harness = _FakeAgyHarness(Path(td), {"prompt_audio_cap": bad_cap})
                prov = self._make_provider(harness, max_retries=2)
                try:
                    with self.assertRaises(AsrError) as ctx:
                        prov.transcribe(wav)
                    self.assertEqual(ctx.exception.retry_kind, "never")
                    self.assertEqual(ctx.exception.retries_used, 0)
                    self.assertIn("agy >= 1.6.7", str(ctx.exception))
                    self.assertEqual(len(harness.rpc_events("session/prompt")), 0)
                    self.assertEqual(len(harness.spawns()), 1)
                finally:
                    prov.close()

        # Missing systemPrompt.append also fails closed with zero retries.
        with tempfile.TemporaryDirectory(prefix="avi-agy-sys-") as td:
            harness = _FakeAgyHarness(Path(td), {"supports_sys_append": False})
            prov = self._make_provider(harness, max_retries=2)
            try:
                with self.assertRaises(AsrError) as ctx:
                    prov.transcribe(wav)
                self.assertEqual(ctx.exception.retry_kind, "never")
                self.assertIn("systemPrompt.append", str(ctx.exception))
                self.assertEqual(len(harness.rpc_events("session/prompt")), 0)
            finally:
                prov.close()

        # Old agy rejecting --gemini-dir fails closed with upgrade hint.
        with tempfile.TemporaryDirectory(prefix="avi-agy-old-") as td:
            harness = _FakeAgyHarness(Path(td), {"unknown_iso_flag": True})
            prov = self._make_provider(harness, max_retries=2)
            try:
                with self.assertRaises(AsrError) as ctx:
                    prov.transcribe(wav)
                self.assertEqual(ctx.exception.retry_kind, "never")
                self.assertIn("1.6.7", str(ctx.exception))
            finally:
                prov.close()

    def test_large_base64_audio_bypasses_text_guard_and_wav_vs_mp3_and_rechunk(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-agy-media-") as td:
            harness = _FakeAgyHarness(Path(td), {"reply_text": "clean long audio"})
            prov = self._make_provider(harness)
            try:
                # 1. With ffmpeg available -> max_chunk_sec is 610s; >=3s audio encodes to 32kbps MP3.
                wav_5s = _make_wav_bytes(5.0)  # ~160 KB WAV -> >213 KB base64 if uncompressed
                fake_mp3 = b"ID3" + (b"\x00" * 160_000)  # >213 KB base64 (> _AGY_MAX_PROMPT_BYTES!)
                with (
                    patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", return_value=fake_mp3) as m_enc,
                ):
                    self.assertEqual(prov.max_chunk_sec, SINGLE_HOP_MAX_CHUNK_SEC)
                    res = prov.transcribe(wav_5s)
                self.assertEqual(res.text, "clean long audio")
                self.assertEqual(res.model, "gemini-helium")
                self.assertTrue(res.is_single_hop_refined)
                self.assertFalse(res.used_fast)
                m_enc.assert_called_once()
                self.assertEqual(m_enc.call_args.kwargs.get("bitrate_kbps"), 32)
                p_evs = harness.rpc_events("session/prompt")
                self.assertEqual(len(p_evs), 1)
                audio_item = [it for it in p_evs[0]["items"] if it["type"] == "audio"][0]
                self.assertEqual(audio_item["mimeType"], "audio/mpeg")
                self.assertGreater(audio_item["b64_len"], _AGY_MAX_PROMPT_BYTES)

                # 2. Short <3s WAV bypasses MP3 compression (no always_compress) -> audio/wav.
                wav_short = _make_wav_bytes(0.5)
                with patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes") as m_no_enc:
                    res_short = prov.transcribe(wav_short)
                m_no_enc.assert_not_called()
                self.assertEqual(res_short.text, "clean long audio")
                p_evs = harness.rpc_events("session/prompt")
                audio_item2 = [it for it in p_evs[-1]["items"] if it["type"] == "audio"][0]
                self.assertEqual(audio_item2["mimeType"], "audio/wav")

                # 3. Without ffmpeg -> max_chunk_sec is 180s.
                with patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value=None):
                    self.assertEqual(prov.max_chunk_sec, AGY_ASR_MAX_CHUNK_SEC)

                # 4. >180s WAV with MP3 encode failure raises AsrRechunkRequiredError(180.0),
                #    and _transcribe_wav_chunks re-splits serially in place!
                wav_200s_stub = _make_wav_bytes(0.4)  # small real WAV, duration patched to 200s
                with (
                    patch("agent_voice_input.asr_providers._prepare_single_hop_audio", return_value=(wav_200s_stub, "wav")),
                    patch("agent_voice_input.asr_providers._try_read_wav_duration_sec", return_value=200.0),
                ):
                    with self.assertRaises(AsrRechunkRequiredError) as ctx_rechunk:
                        prov.transcribe(wav_200s_stub)
                self.assertEqual(ctx_rechunk.exception.max_chunk_sec, AGY_ASR_MAX_CHUNK_SEC)

                # Verify outer _transcribe_wav_chunks serial re-split works end-to-end on real 200s WAV!
                wav_200s = _make_wav_bytes(200.0)
                with (
                    patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    patch(
                        "agent_voice_input.asr_base.encode_wav_to_mp3_bytes",
                        return_value=None,
                    ),
                ):
                    harness.set_cfg({"replies": ["part one", "part two"]})
                    prov2 = self._make_provider(harness)
                    try:
                        harness.state_path.unlink(missing_ok=True)
                        merged, n_chunks, _chunk_secs = _transcribe_wav_chunks(
                            wav_200s,
                            eff_asr=prov2,
                            asr_ctx=AsrContext(),
                            floor_dbfs=-50.0,
                        )
                        self.assertEqual(n_chunks, 2)
                        self.assertEqual(merged.missed_chunks, 0)
                        self.assertIn("part one", merged.text)
                        self.assertIn("part two", merged.text)
                    finally:
                        prov2.close()

                # 5. Dynamic single-hop timeout scales on >60s audio.
                self.assertGreater(
                    effective_single_hop_timeout_sec(60.0, _make_wav_bytes(0.1) + b"\x00" * (32000 * 300)),
                    100.0,
                )
            finally:
                prov.close()

    def test_empty_end_turn_zero_retry_policy_zero_retry_tools_and_echo(self) -> None:
        wav = _make_wav_bytes(0.3)
        # 1. Clean end_turn empty string -> zero retries, returns AsrResult(text=""), cleans .user_uploaded.
        with tempfile.TemporaryDirectory(prefix="avi-agy-empty-") as td:
            harness = _FakeAgyHarness(Path(td), {"reply_text": ""})
            prov = self._make_provider(harness, max_retries=2)
            try:
                res = prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:s1"))
                self.assertEqual(res.text, "")
                self.assertEqual(res.retries, 0)
                prompts_sent = harness.rpc_events("session/prompt")
                self.assertEqual(len(prompts_sent), 1)
                up_dir = Path(prompts_sent[0]["uploaded_dir"])
                # Uncommitted empty session was closed & hot-cleaned (brain/<sid> removed).
                self.assertFalse(up_dir.exists())
                self.assertEqual(len(harness.rpc_events("session/close")), 1)
            finally:
                prov.close()

        # Also verify per-turn .user_uploaded/ deletion on empty string when supports_close=False.
        with tempfile.TemporaryDirectory(prefix="avi-agy-empty-noclose-") as td:
            harness = _FakeAgyHarness(Path(td), {"reply_text": "", "supports_close": False})
            prov = self._make_provider(harness, max_retries=2)
            try:
                res = prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:s1"))
                self.assertEqual(res.text, "")
                self.assertEqual(res.retries, 0)
                prompts_sent = harness.rpc_events("session/prompt")
                self.assertEqual(len(prompts_sent), 1)
                up_dir = Path(prompts_sent[0]["uploaded_dir"])
                self.assertTrue(up_dir.is_dir())
                self.assertEqual(list(up_dir.iterdir()), [])
            finally:
                prov.close()

        # 2. Policy refusal & safety filter -> zero retries, worker discarded.
        for cfg_flag in ({"stop_reason": "refusal"}, {"safety_filter": True}):
            with tempfile.TemporaryDirectory(prefix="avi-agy-pol-") as td:
                harness = _FakeAgyHarness(Path(td), cfg_flag)
                prov = self._make_provider(harness, max_retries=2)
                try:
                    with self.assertRaises(AsrError) as ctx:
                        prov.transcribe(wav)
                    self.assertEqual(ctx.exception.retry_kind, "never")
                    self.assertEqual(ctx.exception.retries_used, 0)
                    self.assertEqual(len(harness.rpc_events("session/prompt")), 1)
                    self.assertIsNone(prov._engine._worker)
                finally:
                    prov.close()

        # 3. Tool calls & permission requests -> fail-closed kills worker with zero retries.
        for cfg_flag in (
            {"emit_tool_call": True},
            {"emit_tool_call_update": True},
            {"emit_permission_request": True},
        ):
            with tempfile.TemporaryDirectory(prefix="avi-agy-tool-") as td:
                harness = _FakeAgyHarness(Path(td), cfg_flag)
                prov = self._make_provider(harness, max_retries=2)
                try:
                    with self.assertRaises(AsrError) as ctx:
                        prov.transcribe(wav)
                    self.assertEqual(ctx.exception.retry_kind, "never")
                    self.assertEqual(ctx.exception.retries_used, 0)
                    self.assertIsNone(prov._engine._worker)
                finally:
                    prov.close()

        # 4. Protocol block echo -> non-retryable error & retires session.
        with tempfile.TemporaryDirectory(prefix="avi-agy-echo-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {"reply_text": '<session_reference_log read_only="true">leaked</session_reference_log>'},
            )
            prov = self._make_provider(harness, max_retries=2)
            try:
                with self.assertRaises(AsrError) as ctx:
                    prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:s1", hotwords=("KestrelDB",)))
                self.assertEqual(ctx.exception.retry_kind, "never")
                self.assertEqual(len(harness.rpc_events("session/close")), 1)
            finally:
                prov.close()

        # 5a. Real auth error (-32000) -> zero retries, non-retryable, single prompt.
        with tempfile.TemporaryDirectory(prefix="avi-agy-auth-") as td:
            harness = _FakeAgyHarness(Path(td), {"auth_error": True})
            prov = self._make_provider(harness, max_retries=2)
            try:
                with self.assertRaises(AsrError) as ctx_auth:
                    prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:s1"))
                self.assertEqual(ctx_auth.exception.retry_kind, "never")
                self.assertEqual(ctx_auth.exception.retries_used, 0)
                self.assertIn("authentication required", str(ctx_auth.exception))
                self.assertEqual(len(harness.rpc_events("session/prompt")), 1)
                self.assertIsNone(prov._engine._worker)
            finally:
                prov.close()

        # 5b. Transient error retries once and cleans .user_uploaded on failure too.
        with tempfile.TemporaryDirectory(prefix="avi-agy-retry-") as td:
            harness = _FakeAgyHarness(Path(td), {"transient_error_once": True, "reply_text": "ok after retry"})
            prov = self._make_provider(harness, max_retries=2)
            try:
                res = prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:s1"))
                self.assertEqual(res.text, "ok after retry")
                self.assertEqual(res.retries, 1)
                p_evs = harness.rpc_events("session/prompt")
                self.assertEqual(len(p_evs), 2)
                for ev in p_evs:
                    up = Path(ev["uploaded_dir"])
                    if up.exists():
                        self.assertEqual(list(up.iterdir()), [])
            finally:
                prov.close()

    def test_branch_a_bounded_reuse_8_turns_ttl_cumulative_and_cleanup_failure_retire(self) -> None:
        wav = _make_wav_bytes(0.3)
        now = [1000.0]

        def _clock() -> float:
            return now[0]

        # 1. Bounded reuse: turns 1..8 reuse same sid; turn 8 rotates + hot-cleans; turn 9 opens new sid.
        #    Every turn immediately deletes files in .user_uploaded/ while preserving .user_uploaded/.
        with tempfile.TemporaryDirectory(prefix="avi-agy-branch-a-") as td:
            harness = _FakeAgyHarness(Path(td))
            prov = self._make_provider(harness, clock_fn=_clock)
            prov._engine.wall_clock_fn = _clock
            try:
                ctx = AsrContext(mode="agent", session_key="cli:bound1")
                for turn in range(1, _AGY_AUDIO_MAX_TURNS + 2):
                    now[0] += 10.0
                    res = prov.transcribe(wav, ctx)
                    self.assertEqual(res.text, f"audio-reply-{turn}")
                    p_ev = harness.rpc_events("session/prompt")[-1]
                    up_dir = Path(p_ev["uploaded_dir"])
                    if turn < _AGY_AUDIO_MAX_TURNS:
                        # Same session still alive; .user_uploaded/ directory kept empty!
                        self.assertTrue(up_dir.is_dir())
                        self.assertEqual(list(up_dir.iterdir()), [])
                    elif turn == _AGY_AUDIO_MAX_TURNS:
                        # Turn 8 rotated & hot-cleaned session brain/<sid> immediately!
                        self.assertFalse(up_dir.exists())

                new_evs = harness.rpc_events("session/new")
                close_evs = harness.rpc_events("session/close")
                p_evs = harness.rpc_events("session/prompt")
                self.assertEqual(len(new_evs), 2)
                self.assertEqual(len(close_evs), 1)
                self.assertEqual(close_evs[0]["sid"], new_evs[0]["sid"])
                # Turns 1..8 all used sess-1; turn 9 used sess-2.
                self.assertEqual(len({e["sid"] for e in p_evs[:_AGY_AUDIO_MAX_TURNS]}), 1)
                self.assertNotEqual(p_evs[_AGY_AUDIO_MAX_TURNS]["sid"], p_evs[0]["sid"])
                # All on 1 single warm worker!
                self.assertEqual(len(harness.spawns()), 1)

                # 2. Idle TTL (>600s) triggers rotation + hot-clean of sess-2 -> sess-3.
                now[0] += _AGY_AUDIO_SESSION_IDLE_TTL_SEC + 5.0
                res_ttl = prov.transcribe(wav, ctx)
                self.assertTrue(res_ttl.text.startswith("audio-reply-"))
                self.assertEqual(len(harness.rpc_events("session/new")), 3)
                self.assertEqual(len(harness.rpc_events("session/close")), 2)

                # 3. Cumulative audio > 600s rotates & closes old session BEFORE opening new session.
                with (
                    patch("agent_voice_input.asr_providers._prepare_single_hop_audio", return_value=(b"mp3", "mp3")),
                    patch("agent_voice_input.asr_providers._try_read_wav_duration_sec", return_value=310.0),
                ):
                    prov.transcribe(wav, ctx)  # 0.3 + 310 = 310.3s <= 600s -> reuses sess-3
                    self.assertEqual(harness.rpc_events("session/prompt")[-1]["sid"], "sess-3")
                    self.assertEqual(len(harness.rpc_events("session/close")), 2)
                    prov.transcribe(wav, ctx)  # 310.3 + 310 > 600s -> closes sess-3 BEFORE opening sess-4
                    self.assertEqual(harness.rpc_events("session/prompt")[-1]["sid"], "sess-4")
                    self.assertEqual(len(harness.rpc_events("session/close")), 3)
                    self.assertEqual(harness.rpc_events("session/close")[-1]["sid"], "sess-3")
                # Subsequent short clip reuses sess-4 (310 + 0.3 <= 600).
                prov.transcribe(wav, ctx)
                self.assertEqual(harness.rpc_events("session/prompt")[-1]["sid"], "sess-4")
                self.assertEqual(len(harness.rpc_events("session/new")), 4)

                # 4. Cleanup failure (unexpected subdir in .user_uploaded/) immediately retires session & worker,
                #    and cold cleanup wipes brain/ including the residual audio file!
                spawns_before = len(harness.spawns())
                next_p_idx = len(harness.rpc_events("session/prompt")) + 1
                harness.set_cfg({"write_extra_uploaded_subdir": next_p_idx})
                res_fail_clean = prov.transcribe(wav, ctx)
                self.assertTrue(res_fail_clean.text.startswith("audio-reply-"))
                failed_up_dir = Path(harness.rpc_events("session/prompt")[-1]["uploaded_dir"])
                # Worker was immediately discarded & cold-cleaned (audio file & brain/ wiped).
                self.assertIsNone(prov._engine._worker)
                self.assertFalse(failed_up_dir.exists())
                # Next turn spawns a brand-new worker and fresh session.
                harness.set_cfg({})
                prov.transcribe(wav, ctx)
                self.assertEqual(len(harness.spawns()), spawns_before + 1)

                # 5. Cleanup PermissionError during safe_unlink_nofollow retires worker & cold cleanup wipes audio.
                spawns_before2 = len(harness.spawns())
                real_unlink = _os_compat.safe_unlink_nofollow

                def _perm_err_on_uploaded(p: Path) -> bool:
                    if p.parent.name == _AGY_AUDIO_UPLOADED_DIR_NAME:
                        raise PermissionError("locked file")
                    return real_unlink(p)

                with patch.object(_os_compat, "safe_unlink_nofollow", side_effect=_perm_err_on_uploaded):
                    prov.transcribe(wav, ctx)
                self.assertIsNone(prov._engine._worker)
                perm_up_dir = Path(harness.rpc_events("session/prompt")[-1]["uploaded_dir"])
                self.assertFalse(perm_up_dir.exists())
                prov.transcribe(wav, ctx)
                self.assertEqual(len(harness.spawns()), spawns_before2 + 1)
            finally:
                iso_root = prov._engine._get_iso_root()
                prov.close()
                if iso_root is not None:
                    self.assertFalse(iso_root.exists())

    def test_secret_output_eviction_drop_thread_general_history_and_lifecycle(self) -> None:
        wav = _make_wav_bytes(0.3)
        with tempfile.TemporaryDirectory(prefix="avi-agy-sec-") as td:
            # 1. Secret output evicts & closes :audio slot immediately.
            harness = _FakeAgyHarness(Path(td), {"reply_text": "use token sk-ant-api03-SECRETTOKEN1234567890"})
            prov = self._make_provider(harness, fast=True)
            try:
                ctx_gen = AsrContext(
                    mode="general",
                    general_history=("[01-01 10:00 Notes] prior note",),
                    general_history_eviction_epoch=1,
                )
                res_sec = prov.transcribe(wav, ctx_gen)
                self.assertIn("sk-ant-api03", res_sec.text)
                self.assertFalse(res_sec.used_fast)
                self.assertEqual(len(harness.rpc_events("session/close")), 1)

                # 2. General history global reuse + eviction_epoch cold rebuild + isolate_session stateless.
                harness.set_cfg({"reply_text": "normal general reply"})
                prov.transcribe(wav, ctx_gen)  # cold sess-2
                prov.transcribe(wav, ctx_gen)  # warm reuse sess-2
                self.assertEqual(len(harness.rpc_events("session/new")), 2)

                ctx_gen_evicted = AsrContext(
                    mode="general",
                    general_history=("[01-01 10:05 Notes] newer note",),
                    general_history_eviction_epoch=2,
                )
                prov.transcribe(wav, ctx_gen_evicted)  # eviction_epoch changed -> cold sess-3 + close sess-2
                self.assertEqual(len(harness.rpc_events("session/new")), 3)
                self.assertEqual(len(harness.rpc_events("session/close")), 2)

                # Explicit drop_audio_thread evicts & closes sess-3.
                self.assertTrue(prov.drop_audio_thread(ctx_gen_evicted))
                self.assertEqual(len(harness.rpc_events("session/close")), 3)

                # isolate_session=True stays stateless and closes immediately.
                prov.transcribe(wav, AsrContext(mode="general", isolate_session=True))
                self.assertEqual(len(harness.rpc_events("session/new")), 4)
                self.assertEqual(len(harness.rpc_events("session/close")), 4)

                # Secret output when session/close fails -> discards worker immediately.
                harness.set_cfg({"reply_text": "sk-proj-SECRETVALUE1234567890", "close_error": True})
                prov.transcribe(wav, ctx_gen_evicted)
                self.assertIsNone(prov._engine._worker)

                # prepare_session() prewarms worker (initialize + session/list, 0 prompts) & subsequent turn reuses it.
                harness.set_cfg({"reply_text": "after prewarm"})
                spawns_before_pw = len(harness.spawns())
                prompts_before_pw = len(harness.rpc_events("session/prompt"))
                prov.prepare_session("cli:prewarm")
                # Join background prewarm thread cleanly without fixed sleep guessing.
                deadline_pw = time.monotonic() + 10.0
                while time.monotonic() < deadline_pw:
                    with prov._engine._state_lock:
                        p_threads = list(prov._engine._prewarm_threads)
                        p_active = prov._engine._prewarm_active
                    if p_threads:
                        for th in p_threads:
                            th.join(timeout=5.0)
                    with prov._engine._state_lock:
                        if prov._engine._prewarm_active == 0 and not prov._engine._prewarm_threads:
                            break
                    if p_active == 0:
                        break
                    time.sleep(0.01)
                self.assertEqual(len(harness.spawns()), spawns_before_pw + 1)
                self.assertEqual(len(harness.rpc_events("session/prompt")), prompts_before_pw)
                self.assertGreaterEqual(len(harness.rpc_events("session/list")), 1)
                res_pw = prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:prewarm"))
                self.assertEqual(res_pw.text, "after prewarm")
                # Reused the prewarmed worker without spawning another process!
                self.assertEqual(len(harness.spawns()), spawns_before_pw + 1)

                # evict_connections lifecycle passthrough.
                self.assertEqual(prov.evict_connections(), 1)
                self.assertEqual(prov.evict_connections(), 0)
            finally:
                prov.close()

    def test_p0_1_permission_fail_fast_all_three_stages_zero_audio_sent(self) -> None:
        """P0-1: Permission requests in session/new, set_config_option, and session/prompt all fail-fast."""
        wav = _make_wav_bytes(0.3)
        for stage, extra_cfg in (
            ("session/new", {}),
            (
                "session/set_config_option",
                {"initial_model": "gemini-4-hydrogen", "models": ["gemini-4-hydrogen", "gemini-helium"]},
            ),
            ("session/prompt", {}),
        ):
            with tempfile.TemporaryDirectory(prefix="avi-agy-perm-") as td:
                harness = _FakeAgyHarness(
                    Path(td),
                    {
                        **extra_cfg,
                        "permission_stage": stage,
                        "permission_hang_after_reject": True,
                    },
                )
                # Use generous 10s timeout to prove fail-fast aborts immediately rather than timing out.
                prov = self._make_provider(harness, max_retries=2, timeout_sec=10.0)
                try:
                    t0 = time.monotonic()
                    with self.assertRaises(AsrError) as ctx:
                        prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:perm"))
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 5.0, f"stage={stage} did not fail-fast (elapsed={elapsed:.2f}s)")
                    self.assertEqual(ctx.exception.retry_kind, "never")
                    self.assertEqual(ctx.exception.retries_used, 0)
                    self.assertIsNone(prov._engine._worker)
                    if stage in ("session/new", "session/set_config_option"):
                        self.assertEqual(len(harness.rpc_events("session/prompt")), 0, stage)
                    else:
                        p_evs = harness.rpc_events("session/prompt")
                        self.assertEqual(len(p_evs), 1)
                        up_dir = Path(p_evs[0]["uploaded_dir"])
                        self.assertFalse(up_dir.exists())
                finally:
                    prov.close()

    def test_p0_1_permission_reject_write_error_never_retries_all_three_stages(self) -> None:
        """P0-1 (R2): StdinPipeWriteError while writing permission rejection must stay non-retryable denied."""
        wav = _make_wav_bytes(0.3)
        real_write = _os_compat.StdinPipeWriter.write

        def _fail_reject_write(self_writer, data: bytes, *args, **kwargs):
            if b'"outcome"' in data:
                raise _os_compat.StdinPipeWriteError("injected reject write failure")
            return real_write(self_writer, data, *args, **kwargs)

        for stage, extra_cfg in (
            ("session/new", {}),
            (
                "session/set_config_option",
                {"initial_model": "gemini-4-hydrogen", "models": ["gemini-4-hydrogen", "gemini-helium"]},
            ),
            ("session/prompt", {}),
        ):
            with tempfile.TemporaryDirectory(prefix="avi-agy-perm-werr-") as td:
                harness = _FakeAgyHarness(
                    Path(td),
                    {
                        **extra_cfg,
                        "permission_stage": stage,
                        "permission_only_spawn_idx": 1,
                        "reply_text": "must never retry on second worker",
                    },
                )
                prov = self._make_provider(harness, max_retries=2, timeout_sec=10.0)
                try:
                    with patch.object(_os_compat.StdinPipeWriter, "write", new=_fail_reject_write):
                        with self.assertRaises(AsrError) as ctx:
                            prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:perm-werr"))
                    self.assertEqual(ctx.exception.retry_kind, "never", stage)
                    self.assertEqual(ctx.exception.retries_used, 0, stage)
                    self.assertIn("permission denied", str(ctx.exception), stage)
                    self.assertEqual(len(harness.spawns()), 1, f"stage={stage} retried on a new worker")
                    self.assertIsNone(prov._engine._worker, stage)
                    if stage in ("session/new", "session/set_config_option"):
                        self.assertEqual(len(harness.rpc_events("session/prompt")), 0, stage)
                    else:
                        p_evs = harness.rpc_events("session/prompt")
                        self.assertEqual(len(p_evs), 1, stage)
                        self.assertFalse(Path(p_evs[0]["uploaded_dir"]).exists(), stage)
                finally:
                    prov.close()

    def test_p0_2_streamed_filter_notice_with_malformed_prompt_result_never_retries(self) -> None:
        """P0-2 (R2): Streamed filter notice + missing/null/false session/prompt result must never retry."""
        wav = _make_wav_bytes(0.3)
        for bad_res in (None, "__omit__", False):
            # 1. Audio mode
            with tempfile.TemporaryDirectory(prefix="avi-agy-flt-mal-a-") as td:
                harness = _FakeAgyHarness(
                    Path(td),
                    {
                        "reply_text": _AGY_FILTER_NOTICE,
                        "prompt_result_override": bad_res,
                        "per_prompt_overrides": {
                            "2": {
                                "reply_text": "must not retry",
                                "prompt_result_override": {"stopReason": "end_turn"},
                            }
                        },
                    },
                )
                prov = self._make_provider(harness, max_retries=2)
                try:
                    with self.assertRaises(AsrError) as ctx:
                        prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:flt-mal-a"))
                    self.assertEqual(ctx.exception.retry_kind, "never", repr(bad_res))
                    self.assertEqual(ctx.exception.retries_used, 0, repr(bad_res))
                    self.assertIn("filter", str(ctx.exception).lower(), repr(bad_res))
                    self.assertEqual(len(harness.rpc_events("session/prompt")), 1, repr(bad_res))
                    self.assertEqual(len(harness.spawns()), 1, repr(bad_res))
                    self.assertIsNone(prov._engine._worker, repr(bad_res))
                    for st in prov._engine._threads.values():
                        self.assertEqual(st.conversation_id, "")
                finally:
                    prov.close()

            # 2. Text mode (AgyRefiner.refine)
            with tempfile.TemporaryDirectory(prefix="avi-agy-flt-mal-t-") as td:
                harness = _FakeAgyHarness(
                    Path(td),
                    {
                        "models": ["gemini-4-hydrogen"],
                        "reply_text": _AGY_FILTER_NOTICE,
                        "prompt_result_override": bad_res,
                        "per_prompt_overrides": {
                            "2": {
                                "reply_text": "must not retry",
                                "prompt_result_override": {"stopReason": "end_turn"},
                            }
                        },
                    },
                )
                cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False))
                ref = AgyRefiner(cfg, env=harness.env, runtime_dir=harness.runtime_dir)
                try:
                    res = ref.refine("original draft text", session_key="cli:flt-mal-t")
                    self.assertEqual(res.used_fallback, "asr_draft", repr(bad_res))
                    self.assertEqual(res.text, "original draft text", repr(bad_res))
                    self.assertEqual(res.retries, 0, repr(bad_res))
                    self.assertIn("filter", res.warning.lower(), repr(bad_res))
                    self.assertEqual(len(harness.rpc_events("session/prompt")), 1, repr(bad_res))
                    self.assertEqual(len(harness.spawns()), 1, repr(bad_res))
                    self.assertIsNone(ref._worker, repr(bad_res))
                    for st in ref._threads.values():
                        self.assertEqual(st.conversation_id, "")
                finally:
                    ref.close()

    def test_p0_2_streamed_text_cannot_mask_final_response_filter_notice(self) -> None:
        """P0-2: Non-empty streamed chunks must never mask an explicit filter notice in result.response."""
        wav = _make_wav_bytes(0.3)
        # 1. Audio mode
        with tempfile.TemporaryDirectory(prefix="avi-agy-flt-audio-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {
                    "reply_text": "partial streamed text before filter",
                    "prompt_result_override": {
                        "stopReason": "end_turn",
                        "response": _AGY_FILTER_NOTICE,
                    },
                },
            )
            prov = self._make_provider(harness, max_retries=2)
            try:
                with self.assertRaises(AsrError) as ctx:
                    prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:flt"))
                self.assertEqual(ctx.exception.retry_kind, "never")
                self.assertEqual(ctx.exception.retries_used, 0)
                self.assertEqual(len(harness.rpc_events("session/prompt")), 1)
                self.assertIsNone(prov._engine._worker)
                for st in prov._engine._threads.values():
                    self.assertEqual(st.conversation_id, "")
            finally:
                prov.close()

        # 2. Text mode (AgyRefiner.refine)
        with tempfile.TemporaryDirectory(prefix="avi-agy-flt-text-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {
                    "models": ["gemini-4-hydrogen"],
                    "reply_text": "partial refined text before filter",
                    "prompt_result_override": {
                        "stopReason": "end_turn",
                        "response": _AGY_FILTER_NOTICE,
                    },
                },
            )
            cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False))
            ref = AgyRefiner(cfg, env=harness.env, runtime_dir=harness.runtime_dir)
            try:
                res = ref.refine("original draft text", session_key="cli:flt-text")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.text, "original draft text")
                self.assertEqual(res.retries, 0)
                self.assertEqual(len(harness.rpc_events("session/prompt")), 1)
                self.assertIsNone(ref._worker)
                for st in ref._threads.values():
                    self.assertEqual(st.conversation_id, "")
            finally:
                ref.close()

    def test_p1_1_malformed_rpc_result_rejected_and_audio_model_switch_confirmed(self) -> None:
        """P1-1: Reject malformed non-Mapping/missing RPC results & require confirmed audio model switch."""
        wav = _make_wav_bytes(0.3)
        # 1. session/prompt result=false and omitted result are rejected (never treated as empty transcript).
        for bad_res in (False, "__omit__"):
            with tempfile.TemporaryDirectory(prefix="avi-agy-mal-p-") as td:
                harness = _FakeAgyHarness(
                    Path(td),
                    {"reply_text": "", "prompt_result_override": bad_res},
                )
                prov = self._make_provider(harness, max_retries=0)
                try:
                    with self.assertRaises(AsrError):
                        prov.transcribe(wav)
                    self.assertIsNone(prov._engine._worker)
                finally:
                    prov.close()

        # 2. Initial model is disallowed (claude-opus-4-6) -> switch to gemini-helium MUST be confirmed.
        bad_switch_results = [
            False,
            "__omit__",
            {},
            {
                "configOptions": [
                    {
                        "id": "model",
                        "currentValue": "claude-opus-4-6",
                        "options": [{"value": "claude-opus-4-6"}, {"value": "gemini-helium"}],
                    }
                ]
            },
        ]
        for bad_cfg_res in bad_switch_results:
            with tempfile.TemporaryDirectory(prefix="avi-agy-sw-") as td:
                harness = _FakeAgyHarness(
                    Path(td),
                    {
                        "initial_model": "claude-opus-4-6",
                        "models": ["claude-opus-4-6", "gemini-helium"],
                        "set_config_result_override": bad_cfg_res,
                    },
                )
                prov = self._make_provider(harness, max_retries=0)
                try:
                    with self.assertRaises(AsrError):
                        prov.transcribe(wav)
                    self.assertEqual(len(harness.rpc_events("session/prompt")), 0, repr(bad_cfg_res))
                    self.assertIsNone(prov._engine._worker)
                    p_st, _p_ms, _p_detail = prov.probe_ping(timeout_sec=10.0)
                    self.assertEqual(p_st, "FAIL", repr(bad_cfg_res))
                finally:
                    prov.close()

        # 3. Confirmed switch from disallowed claude-opus-4-6 -> gemini-helium succeeds cleanly.
        with tempfile.TemporaryDirectory(prefix="avi-agy-sw-ok-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {
                    "initial_model": "claude-opus-4-6",
                    "models": ["claude-opus-4-6", "gemini-helium"],
                    "reply_text": "switched ok",
                },
            )
            prov = self._make_provider(harness, max_retries=0)
            try:
                p_st, _p_ms, p_detail = prov.probe_ping(timeout_sec=10.0)
                self.assertEqual(p_st, "OK", p_detail)
                res = prov.transcribe(wav)
                self.assertEqual(res.text, "switched ok")
                self.assertEqual(res.model, "gemini-helium")
            finally:
                prov.close()

    def test_p1_2_upstream_cancelled_vs_local_cancel_and_post_response_commit_recheck(self) -> None:
        """P1-2: Distinguish upstream stopReason=cancelled from local cancel; re-check commit invariants."""
        wav = _make_wav_bytes(0.3)
        # 1. Upstream result stopReason=cancelled (without local cancel) -> non-retryable error, never empty ok.
        with tempfile.TemporaryDirectory(prefix="avi-agy-upcan1-") as td:
            harness = _FakeAgyHarness(Path(td), {"reply_text": "", "stop_reason": "cancelled"})
            prov = self._make_provider(harness, max_retries=2)
            try:
                with self.assertRaises(AsrError) as ctx:
                    prov.transcribe(wav)
                self.assertEqual(ctx.exception.retry_kind, "never")
                self.assertEqual(ctx.exception.retries_used, 0)
                self.assertEqual(len(harness.rpc_events("session/prompt")), 1)
            finally:
                prov.close()

        # 2. Upstream JSON-RPC error with data.stopReason=cancelled -> non-retryable error.
        with tempfile.TemporaryDirectory(prefix="avi-agy-upcan2-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {
                    "prompt_error_override": {
                        "code": -32001,
                        "message": "cancelled by upstream",
                        "data": {"stopReason": "cancelled"},
                    }
                },
            )
            prov = self._make_provider(harness, max_retries=2)
            try:
                with self.assertRaises(AsrError) as ctx:
                    prov.transcribe(wav)
                self.assertEqual(ctx.exception.retry_kind, "never")
                self.assertEqual(ctx.exception.retries_used, 0)
            finally:
                prov.close()

        # 3. Multi-chunk: chunk 2 hits upstream stopReason=cancelled -> fails entire _transcribe_wav_chunks!
        with tempfile.TemporaryDirectory(prefix="avi-agy-upcan-mc-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {
                    "replies": ["chunk one ok", ""],
                    "per_prompt_overrides": {"2": {"stop_reason": "cancelled", "reply_text": ""}},
                },
            )
            prov = self._make_provider(harness, max_retries=0)
            try:
                wav_200s = _make_wav_bytes(200.0)
                with (
                    patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value=None),
                ):
                    with self.assertRaises(AsrError) as ctx_mc:
                        _transcribe_wav_chunks(
                            wav_200s,
                            eff_asr=prov,
                            asr_ctx=AsrContext(mode="agent", session_key="cli:mc"),
                            floor_dbfs=-50.0,
                        )
                self.assertEqual(ctx_mc.exception.retry_kind, "never")
            finally:
                prov.close()

        # 4. Post-response late local cancel during normalize_fn -> empty result, SID never committed, worker discarded.
        with tempfile.TemporaryDirectory(prefix="avi-agy-latecan-") as td:
            harness = _FakeAgyHarness(Path(td), {"reply_text": "hello world"})
            prov = self._make_provider(harness, max_retries=0)
            try:
                tok = CancelToken()

                def _cancel_in_norm(txt: str) -> str:
                    tok.cancel("user_cancel")
                    return txt

                res = prov._engine.transcribe_audio(
                    base64.b64encode(wav).decode("ascii"),
                    mime_type="audio/wav",
                    audio_duration_sec=0.3,
                    mode="agent",
                    session_key="cli:late-cancel",
                    normalize_fn=_cancel_in_norm,
                    cancel_token=tok,
                )
                self.assertEqual(res.text, "")
                self.assertIsNone(prov._engine._worker)
                for st in prov._engine._threads.values():
                    self.assertEqual(st.conversation_id, "")
            finally:
                prov.close()

        # 5. Post-response budget expired or worker invalidated before commit -> SID never committed.
        with tempfile.TemporaryDirectory(prefix="avi-agy-latebgt-") as td:
            now = [100.0]
            harness = _FakeAgyHarness(Path(td), {"reply_text": "finished late"})
            prov = self._make_provider(harness, max_retries=0, timeout_sec=5.0, clock_fn=lambda: now[0])
            prov._engine.wall_clock_fn = lambda: now[0]
            try:
                def _expire_budget_in_norm(txt: str) -> str:
                    now[0] += 10.0  # push past overall_deadline
                    return txt

                res_b = prov._engine.transcribe_audio(
                    base64.b64encode(wav).decode("ascii"),
                    mime_type="audio/wav",
                    audio_duration_sec=0.3,
                    mode="agent",
                    session_key="cli:late-budget",
                    timeout_sec=5.0,
                    normalize_fn=_expire_budget_in_norm,
                )
                self.assertEqual(res_b.text, "finished late")
                self.assertIsNone(prov._engine._worker)
                for st in prov._engine._threads.values():
                    self.assertEqual(st.conversation_id, "")

                # Worker invalidated during normalize_fn -> SID never committed.
                def _kill_worker_in_norm(txt: str) -> str:
                    if prov._engine._worker is not None:
                        prov._engine._worker.closed = True
                    return txt

                res_w = prov._engine.transcribe_audio(
                    base64.b64encode(wav).decode("ascii"),
                    mime_type="audio/wav",
                    audio_duration_sec=0.3,
                    mode="agent",
                    session_key="cli:dead-worker",
                    timeout_sec=5.0,
                    normalize_fn=_kill_worker_in_norm,
                )
                self.assertEqual(res_w.text, "finished late")
                for st in prov._engine._threads.values():
                    self.assertEqual(st.conversation_id, "")
            finally:
                prov.close()

    def test_p1_1_redact_secrets_cancel_and_budget_exhaustion_never_commit_sid(self) -> None:
        """P1-1 (R2): Cancel or budget expiry during redact_secrets() must never commit or reuse the SID."""
        import agent_voice_input.refiner_agy as refiner_agy_mod

        wav = _make_wav_bytes(0.3)
        real_redact = refiner_agy_mod.redact_secrets

        # 1. Local cancel injected during redact_secrets() -> empty result, SID not committed/reused.
        with tempfile.TemporaryDirectory(prefix="avi-agy-redcan-") as td:
            harness = _FakeAgyHarness(Path(td), {"replies": ["redact cancel turn", "follow up clean"]})
            prov = self._make_provider(harness, max_retries=0)
            tok = CancelToken()
            fired = [False]

            def _cancel_in_redact(text: str, *args, **kwargs) -> str:
                if not fired[0] and text == "redact cancel turn":
                    fired[0] = True
                    tok.cancel("user_cancel")
                return real_redact(text, *args, **kwargs)

            ctx = AsrContext(mode="agent", session_key="cli:redact-cancel")
            try:
                with patch.object(refiner_agy_mod, "redact_secrets", side_effect=_cancel_in_redact):
                    res1 = prov.transcribe(wav, ctx, cancel_token=tok)
                self.assertTrue(fired[0])
                self.assertEqual(res1.text, "")
                self.assertIsNone(prov._engine._worker)
                for st in prov._engine._threads.values():
                    self.assertEqual(st.conversation_id, "")

                # Next turn must NOT reuse sess-1.
                res2 = prov.transcribe(wav, ctx)
                self.assertEqual(res2.text, "follow up clean")
                p_evs = harness.rpc_events("session/prompt")
                self.assertEqual([p["sid"] for p in p_evs], ["sess-1", "sess-2"])
            finally:
                prov.close()

        # 2. Budget exhaustion injected during redact_secrets() -> SID not committed/reused.
        with tempfile.TemporaryDirectory(prefix="avi-agy-redbgt-") as td:
            now = [200.0]
            harness = _FakeAgyHarness(Path(td), {"replies": ["redact budget turn", "follow up fresh"]})
            prov = self._make_provider(harness, max_retries=0, timeout_sec=5.0, clock_fn=lambda: now[0])
            prov._engine.wall_clock_fn = lambda: now[0]
            fired_b = [False]

            def _expire_in_redact(text: str, *args, **kwargs) -> str:
                if not fired_b[0] and text == "redact budget turn":
                    fired_b[0] = True
                    now[0] += 10.0  # exceed overall_deadline during redaction
                return real_redact(text, *args, **kwargs)

            ctx = AsrContext(mode="agent", session_key="cli:redact-budget")
            try:
                with patch.object(refiner_agy_mod, "redact_secrets", side_effect=_expire_in_redact):
                    res1 = prov.transcribe(wav, ctx)
                self.assertTrue(fired_b[0])
                self.assertEqual(res1.text, "redact budget turn")
                self.assertIsNone(prov._engine._worker)
                for st in prov._engine._threads.values():
                    self.assertEqual(st.conversation_id, "")

                # Next turn must open a fresh sess-2 rather than reusing sess-1.
                res2 = prov.transcribe(wav, ctx)
                self.assertEqual(res2.text, "follow up fresh")
                p_evs = harness.rpc_events("session/prompt")
                self.assertEqual([p["sid"] for p in p_evs], ["sess-1", "sess-2"])
            finally:
                prov.close()

    def test_p1_3_cumulative_and_single_clip_600s_boundaries(self) -> None:
        """P1-3: Verify 590+610, 310+310, exact 600s (300+300), and single 610s rotation rules."""
        wav = _make_wav_bytes(0.3)

        def _run_case(durations: list[float]) -> tuple[list[dict], list[dict], dict[str, str]]:
            with tempfile.TemporaryDirectory(prefix="avi-agy-600-") as td:
                harness = _FakeAgyHarness(Path(td))
                prov = self._make_provider(harness, max_retries=0)
                ctx = AsrContext(mode="agent", session_key="cli:dur")
                try:
                    with patch("agent_voice_input.asr_providers._prepare_single_hop_audio", return_value=(b"mp3", "mp3")):
                        for d in durations:
                            with patch("agent_voice_input.asr_providers._try_read_wav_duration_sec", return_value=d):
                                prov.transcribe(wav, ctx)
                    active_cids = {str(k): v.conversation_id for k, v in prov._engine._threads.items()}
                    return harness.rpc_events(), harness.rpc_events("session/prompt"), active_cids
                finally:
                    prov.close()

        # Case 1: 590 + 610 -> turn 1 uses sess-1; turn 2 closes sess-1 FIRST, opens isolated sess-2, then closes sess-2!
        rpcs1, prompts1, active1 = _run_case([590.0, 610.0])
        self.assertEqual([p["sid"] for p in prompts1], ["sess-1", "sess-2"])
        seq1 = [(e["method"], e.get("sid")) for e in rpcs1 if e["method"] in ("session/new", "session/close")]
        self.assertEqual(
            seq1,
            [
                ("session/new", "sess-1"),
                ("session/close", "sess-1"),
                ("session/new", "sess-2"),
                ("session/close", "sess-2"),
            ],
        )
        self.assertTrue(all(cid == "" for cid in active1.values()))

        # Case 2: 310 + 310 -> 310+310 > 600 rotates & closes sess-1 BEFORE opening sess-2; sess-2 stays active!
        rpcs2, prompts2, active2 = _run_case([310.0, 310.0])
        self.assertEqual([p["sid"] for p in prompts2], ["sess-1", "sess-2"])
        seq2 = [(e["method"], e.get("sid")) for e in rpcs2 if e["method"] in ("session/new", "session/close")]
        self.assertEqual(
            seq2,
            [
                ("session/new", "sess-1"),
                ("session/close", "sess-1"),
                ("session/new", "sess-2"),
            ],
        )
        self.assertIn("sess-2", active2.values())

        # Case 3: Exact 600s (300 + 300) + follow-up 10s -> 300+300 reuses sess-1 then closes on completion; 10s opens sess-2!
        rpcs3, prompts3, active3 = _run_case([300.0, 300.0, 10.0])
        self.assertEqual([p["sid"] for p in prompts3], ["sess-1", "sess-1", "sess-2"])
        seq3 = [(e["method"], e.get("sid")) for e in rpcs3 if e["method"] in ("session/new", "session/close")]
        self.assertEqual(
            seq3,
            [
                ("session/new", "sess-1"),
                ("session/close", "sess-1"),
                ("session/new", "sess-2"),
            ],
        )
        self.assertIn("sess-2", active3.values())

        # Case 4: Single 610s clip -> isolated sess-1 closed immediately on completion; follow-up 10s opens sess-2!
        rpcs4, prompts4, active4 = _run_case([610.0, 10.0])
        self.assertEqual([p["sid"] for p in prompts4], ["sess-1", "sess-2"])
        seq4 = [(e["method"], e.get("sid")) for e in rpcs4 if e["method"] in ("session/new", "session/close")]
        self.assertEqual(
            seq4,
            [
                ("session/new", "sess-1"),
                ("session/close", "sess-1"),
                ("session/new", "sess-2"),
            ],
        )
        self.assertIn("sess-2", active4.values())

    def test_p1_4_persistent_lock_fails_turn_and_cold_clean_detaches_to_fresh_iso_dir(self) -> None:
        """P1-4: Persistent file lock failing both per-turn and cold clean detaches old iso dir -> fresh <id2>."""
        wav = _make_wav_bytes(0.3)
        with tempfile.TemporaryDirectory(prefix="avi-agy-p14-") as td:
            harness = _FakeAgyHarness(Path(td))
            prov = self._make_provider(harness, max_retries=0)
            ctx = AsrContext(mode="agent", session_key="cli:lock")
            locked_iso_root: list[Path] = []
            real_unlink = _os_compat.safe_unlink_nofollow
            real_rmtree = _os_compat.safe_rmtree_nofollow

            def _locked_unlink(p: Path) -> bool:
                if p.parent.name == _AGY_AUDIO_UPLOADED_DIR_NAME:
                    if not locked_iso_root:
                        # iso_root / avi-iso / brain / sid / .user_uploaded / file
                        locked_iso_root.append(p.parents[4])
                    if locked_iso_root and p.is_relative_to(locked_iso_root[0]):
                        raise PermissionError("persistent file handle lock")
                return real_unlink(p)

            def _locked_rmtree(p: Path, *, ignore_errors: bool = False, on_error=None) -> bool:
                if locked_iso_root and p.name == "brain" and p.is_relative_to(locked_iso_root[0]):
                    exc = PermissionError("persistent brain lock")
                    if on_error is not None:
                        on_error(p, exc)
                    if ignore_errors:
                        return False
                    raise exc
                return real_rmtree(p, ignore_errors=ignore_errors, on_error=on_error)

            try:
                with (
                    patch.object(_os_compat, "safe_unlink_nofollow", side_effect=_locked_unlink),
                    patch.object(_os_compat, "safe_rmtree_nofollow", side_effect=_locked_rmtree),
                ):
                    res1 = prov.transcribe(wav, ctx)
                self.assertEqual(res1.text, "audio-reply-1")
                self.assertEqual(len(locked_iso_root), 1)
                iso1 = locked_iso_root[0]
                up1 = Path(harness.rpc_events("session/prompt")[0]["uploaded_dir"])
                # Original audio file remained under locked iso1 (simulating persistent lock).
                self.assertTrue(up1.exists())
                self.assertTrue(list(up1.iterdir()))
                # Cold cleanup could not confirm brain/ removal -> old iso1 was detached, NOT reused!
                self.assertIsNone(prov._engine._worker)
                self.assertIsNone(prov._engine._get_iso_root())

                # Next turn spawns into a brand-new isolated instance directory iso2 != iso1.
                res2 = prov.transcribe(wav, ctx)
                self.assertEqual(res2.text, "audio-reply-2")
                iso2 = prov._engine._get_iso_root()
                self.assertIsNotNone(iso2)
                assert iso2 is not None
                self.assertNotEqual(iso2.resolve(), iso1.resolve())
                # Verify old audio from iso1 is completely isolated from iso2.
                self.assertFalse((iso2 / _AGY_ISO_APP_DIR_NAME / "brain" / "sess-1").exists())
            finally:
                prov.close()

    def test_p2_1_warm_secret_output_closes_sid_exactly_once(self) -> None:
        """P2-1: Warm turn secret eviction closes the SID synchronously exactly once (no double close)."""
        wav = _make_wav_bytes(0.3)
        with tempfile.TemporaryDirectory(prefix="avi-agy-p21-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {
                    "replies": [
                        "normal warm setup",
                        "leaked token sk-ant-api03-SECRETTOKEN1234567890",
                        "clean cold rebuild",
                    ]
                },
            )
            prov = self._make_provider(harness, max_retries=0)
            ctx = AsrContext(mode="agent", session_key="cli:p21")
            try:
                prov.transcribe(wav, ctx)  # cold sess-1
                prov.transcribe(wav, ctx)  # warm sess-1 -> secret hit -> evict once!
                close_evs = harness.rpc_events("session/close")
                self.assertEqual(len(close_evs), 1, f"expected 1 session/close, got {close_evs}")
                self.assertEqual(close_evs[0]["sid"], "sess-1")
                prov.transcribe(wav, ctx)  # cold sess-2
                self.assertEqual(
                    [p["sid"] for p in harness.rpc_events("session/prompt")],
                    ["sess-1", "sess-1", "sess-2"],
                )
            finally:
                prov.close()

    def test_p2_2_cold_trim_drops_prior_reports_accurate_stats(self) -> None:
        """P2-2: Cold trimming that drops <prior_session_reference> reports used_prior_session=False & sent stats."""
        wav = _make_wav_bytes(0.3)
        with tempfile.TemporaryDirectory(prefix="avi-agy-p22-") as td:
            harness = _FakeAgyHarness(Path(td), {"reply_text": "trimmed ok"})
            prov = self._make_provider(harness, max_retries=0)
            prior_blk = (
                PRIOR_SESSION_PREFIX
                + ("\n\n".join(f"[User] old session turn {i} context" for i in range(120)))
                + PRIOR_SESSION_SUFFIX
            )
            sess_blk = (
                _SESSION_REF_PREFIX
                + ("\n\n".join(f"[User] recent turn {i} line payload" for i in range(180)))
                + SESSION_REF_SUFFIX
            )
            ctx_cut = AsrContext(
                mode="agent",
                session_key="cli:p22-cut",
                single_hop_prepared=True,
                context_blocks=(prior_blk, sess_blk),
            )
            ctx_zero = AsrContext(
                mode="agent",
                session_key="cli:p22-zero",
                single_hop_prepared=True,
                context_blocks=(prior_blk, sess_blk),
            )
            ctx_full = AsrContext(
                mode="agent",
                session_key="cli:p22-full",
                single_hop_prepared=True,
                context_blocks=(prior_blk, sess_blk),
            )
            input_total_chars = len(prior_blk) + len(sess_blk)
            try:
                # 1. Partial cold trim: drops prior_blk completely and head-cuts sess_blk -> used_prior=False, chunks=1.
                with patch("agent_voice_input.refiner_agy._AGY_MAX_PROMPT_BYTES", 5000):
                    res_cut = prov.transcribe(wav, ctx_cut)
                self.assertEqual(res_cut.text, "trimmed ok")
                self.assertFalse(res_cut.used_prior_session)
                self.assertEqual(res_cut.context_chunks, 1)
                self.assertGreater(res_cut.context_chars, 0)
                self.assertLess(res_cut.context_chars, len(sess_blk))
                p_items = harness.rpc_events("session/prompt")[-1]["items"]
                leading_sent = p_items[0]["text"] if p_items and p_items[0]["type"] == "text" else ""
                self.assertIn("<session_reference_log", leading_sent)
                self.assertNotIn("<prior_session_reference", leading_sent)

                # 1b. Warm follow-up on the same session preserves logical delta watermark,
                #     kept_prior=False, AND cold-trimmed context stats without rebounding!
                res_warm = prov.transcribe(wav, ctx_cut)
                self.assertFalse(res_warm.used_prior_session)
                self.assertEqual(res_warm.context_chunks, res_cut.context_chunks)
                self.assertEqual(res_warm.context_chars, res_cut.context_chars)
                self.assertLess(res_warm.context_chars, input_total_chars)
                self.assertEqual(
                    harness.rpc_events("session/prompt")[-1]["sid"],
                    harness.rpc_events("session/prompt")[-2]["sid"],
                )

                # 1c. Warm follow-up with appended session delta grows stats by delta only (no rebound).
                extra_turn = "\n\n[User] brand new appended warm turn"
                sess_blk_grown = sess_blk[: -len(SESSION_REF_SUFFIX)] + extra_turn + SESSION_REF_SUFFIX
                ctx_cut_grown = AsrContext(
                    mode="agent",
                    session_key="cli:p22-cut",
                    single_hop_prepared=True,
                    context_blocks=(prior_blk, sess_blk_grown),
                )
                res_warm_grown = prov.transcribe(wav, ctx_cut_grown)
                self.assertFalse(res_warm_grown.used_prior_session)
                self.assertEqual(res_warm_grown.context_chunks, 1)
                self.assertEqual(res_warm_grown.context_chars, res_cut.context_chars + len(extra_turn))
                self.assertEqual(
                    harness.rpc_events("session/prompt")[-1]["sid"],
                    harness.rpc_events("session/prompt")[-2]["sid"],
                )

                # 2. Extreme cold trim (fresh session key): drops ALL history blocks -> used_prior=False, chunks=0, chars=0.
                with patch("agent_voice_input.refiner_agy._AGY_MAX_PROMPT_BYTES", 2000):
                    res_zero = prov.transcribe(wav, ctx_zero)
                self.assertFalse(res_zero.used_prior_session)
                self.assertEqual(res_zero.context_chunks, 0)
                self.assertEqual(res_zero.context_chars, 0)

                # 2b. Warm follow-up after extreme cold trim keeps 0/0 with identical context,
                #     and reflects only newly appended delta when session grows.
                res_zero_warm = prov.transcribe(wav, ctx_zero)
                self.assertFalse(res_zero_warm.used_prior_session)
                self.assertEqual(res_zero_warm.context_chunks, 0)
                self.assertEqual(res_zero_warm.context_chars, 0)

                ctx_zero_grown = AsrContext(
                    mode="agent",
                    session_key="cli:p22-zero",
                    single_hop_prepared=True,
                    context_blocks=(prior_blk, sess_blk_grown),
                )
                res_zero_delta = prov.transcribe(wav, ctx_zero_grown)
                self.assertFalse(res_zero_delta.used_prior_session)
                self.assertEqual(res_zero_delta.context_chunks, 1)
                self.assertEqual(res_zero_delta.context_chars, len(extra_turn))
                res_zero_delta2 = prov.transcribe(wav, ctx_zero_grown)
                self.assertEqual(res_zero_delta2.context_chunks, 1)
                self.assertEqual(res_zero_delta2.context_chars, len(extra_turn))

                # 3. Unconstrained cold budget (fresh session key): keeps both blocks -> used_prior=True, chunks=2, full chars.
                res_full = prov.transcribe(wav, ctx_full)
                self.assertTrue(res_full.used_prior_session)
                self.assertEqual(res_full.context_chunks, 2)
                self.assertEqual(res_full.context_chars, input_total_chars)
            finally:
                prov.close()

        # 4. Pipeline end-to-end: when agy drops candidate <prior_session_reference>,
        #    PipelineResult.ctx_fallback must NOT be overwritten to "prior_session".
        from agent_voice_input.session_ctx import SessionTracker

        class _StaticZeroTurnTracker(SessionTracker):
            def __init__(self, prior_chunk: str, prior_hw: list[str], *, home: Path) -> None:
                super().__init__(home_dir=home, env={"HOME": str(home)})
                self._p_chunk = prior_chunk
                self._p_hw = prior_hw

            @property
            def last_route_evidence(self):
                return type("_Ev", (), {"zero_turn_cli": "claude", "zero_turn_ambiguous": False})()

            def sync_session(self, *args, **kwargs):
                return None

            def resolve_zero_turn_prior(self, *args, **kwargs):
                return self._p_chunk, list(self._p_hw)

            def build_workspace_hotwords(self, cwd: str):
                del cwd
                return []

        with tempfile.TemporaryDirectory(prefix="avi-agy-p21-pipe-") as td:
            root = Path(td)
            repo = root / "proj"
            repo.mkdir()
            harness = _FakeAgyHarness(root, {"reply_text": "pipe prior test"})
            cfg_pipe = Config(
                asr=AsrConfig(provider="agy", max_retries=0),
                refiner=RefinerConfig(provider="auto", cold_start_fallback="auto", include_git_status=False),
            )
            creds_pipe = resolve_credentials(cfg_pipe, env=harness.env)
            win_cli = ForegroundWindow(process="Ghostty", title="claude", cwd=str(repo))
            big_prior = "\n\n".join(f"[Speaker] prior turn {i} detail payload" for i in range(150))
            wav_voiced = _make_wav_bytes(0.4)
            tr_hw = _StaticZeroTurnTracker(big_prior, ["KestrelDB"], home=root / "home")
            tr_only = _StaticZeroTurnTracker(big_prior, [], home=root / "home")
            try:
                # 4a. Dropped prior + prior hotwords -> ctx_fallback == "prior_hotwords"
                with patch("agent_voice_input.refiner_agy._AGY_MAX_PROMPT_BYTES", 2000):
                    r_hw = run_pipeline_once(
                        wav_voiced,
                        cfg=cfg_pipe,
                        tracker=tr_hw,
                        origin_window=win_cli,
                        env=harness.env,
                        runtime_dir=harness.runtime_dir,
                        creds=creds_pipe,
                        dry_run=True,
                    )
                self.assertTrue(r_hw.ok)
                self.assertEqual(r_hw.ctx_fallback, "prior_hotwords")
                self.assertIsNotNone(r_hw.asr)
                assert r_hw.asr is not None
                self.assertFalse(r_hw.asr.used_prior_session)

                # 4b. Dropped prior + NO prior hotwords -> ctx_fallback == ""
                with patch("agent_voice_input.refiner_agy._AGY_MAX_PROMPT_BYTES", 2000):
                    r_none = run_pipeline_once(
                        wav_voiced,
                        cfg=cfg_pipe,
                        tracker=tr_only,
                        origin_window=win_cli,
                        env=harness.env,
                        runtime_dir=harness.runtime_dir,
                        creds=creds_pipe,
                        dry_run=True,
                    )
                self.assertTrue(r_none.ok)
                self.assertEqual(r_none.ctx_fallback, "")
                self.assertIsNotNone(r_none.asr)
                assert r_none.asr is not None
                self.assertFalse(r_none.asr.used_prior_session)

                # 4c. Kept prior (unconstrained budget) -> ctx_fallback == "prior_session"
                r_kept = run_pipeline_once(
                    wav_voiced,
                    cfg=cfg_pipe,
                    tracker=tr_only,
                    origin_window=win_cli,
                    env=harness.env,
                    runtime_dir=harness.runtime_dir,
                    creds=creds_pipe,
                    dry_run=True,
                )
                self.assertTrue(r_kept.ok)
                self.assertEqual(r_kept.ctx_fallback, "prior_session")
                self.assertIsNotNone(r_kept.asr)
                assert r_kept.asr is not None
                self.assertTrue(r_kept.asr.used_prior_session)
            finally:
                tr_hw.close()
                tr_only.close()

    def test_p1_7_real_inflight_cancel_timeout_missing_sid_cross_chunk_secret_and_mixed_empty_chunks(self) -> None:
        """P1-7: Real in-flight cancel/timeout, missing/invalid SID, cross-chunk secret eviction, mixed empty chunks."""
        wav = _make_wav_bytes(0.3)

        # 1. Real in-flight CancelToken aborts blocking session/prompt cleanly, kills worker, releases lock & cleans media.
        with tempfile.TemporaryDirectory(prefix="avi-agy-can-") as td:
            marker = Path(td) / "prompt_entered.json"
            harness = _FakeAgyHarness(Path(td), {"prompt_block_marker_path": str(marker)})
            prov = self._make_provider(harness, max_retries=0, timeout_sec=15.0)
            tok = CancelToken()
            out_box: list[AsrResult] = []
            err_box: list[BaseException] = []

            def _run() -> None:
                try:
                    out_box.append(prov.transcribe(wav, AsrContext(mode="agent", session_key="cli:c1"), cancel_token=tok))
                except BaseException as exc:  # pragma: no cover
                    err_box.append(exc)

            try:
                th = threading.Thread(target=_run, daemon=True)
                th.start()
                dl = time.monotonic() + 10.0
                while not marker.exists() and time.monotonic() < dl:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "fake agy never entered session/prompt")
                meta = json.loads(marker.read_text(encoding="utf-8"))
                tok.cancel("user_cancel")
                th.join(timeout=5.0)
                self.assertFalse(th.is_alive())
                self.assertEqual(err_box, [])
                self.assertEqual(len(out_box), 1)
                self.assertEqual(out_box[0].text, "")
                self.assertIsNone(prov._engine._worker)
                # Lock is released & media cleaned.
                self.assertTrue(prov._engine._worker_lock.acquire(blocking=False))
                prov._engine._worker_lock.release()
                self.assertFalse(Path(meta["uploaded_dir"]).exists())
            finally:
                prov.close()

        # 2. Real in-flight timeout raises AsrError, stops worker, releases lock & cleans media.
        #    Prewarm worker + loaded session first so Turn 2 goes straight into session/prompt
        #    without spawn/handshake latency, and unconditionally assert marker + cleanup.
        with tempfile.TemporaryDirectory(prefix="avi-agy-tmo-") as td:
            marker = Path(td) / "prompt_tmo.json"
            harness = _FakeAgyHarness(Path(td), {"reply_text": "prewarm ok"})
            prov = self._make_provider(harness, max_retries=0, timeout_sec=15.0)
            ctx_tmo_arg = AsrContext(mode="agent", session_key="cli:t1")
            try:
                pre_res = prov.transcribe(wav, ctx_tmo_arg)
                self.assertEqual(pre_res.text, "prewarm ok")
                self.assertIsNotNone(prov._engine._worker)
                self.assertEqual(len(harness.spawns()), 1)

                harness.set_cfg({"prompt_block_marker_path": str(marker)})
                with self.assertRaises(AsrError) as ctx_tmo:
                    prov.transcribe(wav, ctx_tmo_arg, deadline=time.monotonic() + 0.8)
                self.assertIn("timeout", ctx_tmo.exception.retry_reason)
                self.assertIsNone(prov._engine._worker)
                self.assertTrue(prov._engine._worker_lock.acquire(blocking=False))
                prov._engine._worker_lock.release()
                self.assertEqual(len(harness.spawns()), 1)
                self.assertTrue(marker.exists(), "fake agy never entered session/prompt before timeout")
                meta = json.loads(marker.read_text(encoding="utf-8"))
                self.assertEqual(meta["prompt_idx"], 2)
                self.assertEqual(meta["sid"], "sess-1")
                self.assertTrue(meta["uploaded_dir"])
                self.assertFalse(Path(meta["uploaded_dir"]).exists())
            finally:
                prov.close()

        # 3. Missing SID and invalid traversal SID both fail before session/prompt.
        for bad_new in ({}, {"sessionId": "../escape"}):
            with tempfile.TemporaryDirectory(prefix="avi-agy-sid-") as td:
                harness = _FakeAgyHarness(Path(td), {"new_session_override": bad_new})
                prov = self._make_provider(harness, max_retries=0)
                try:
                    with self.assertRaises(AsrError):
                        prov.transcribe(wav)
                    self.assertEqual(len(harness.rpc_events("session/prompt")), 0)
                    self.assertIsNone(prov._engine._worker)
                finally:
                    prov.close()

        # 4. Cross-chunk secret eviction (400s WAV -> MP3 fails -> serial re-split into 3 chunks):
        #    chunks 0+1 form Bearer JWT secret -> sess-1 is evicted & closed BEFORE chunk 2 runs on sess-2;
        #    also verify eviction holds when chunk 2 is cancelled!
        wav_400s = _make_wav_bytes(400.0)
        sec_ctx = AsrContext(mode="agent", session_key="cli:xsec")
        with tempfile.TemporaryDirectory(prefix="avi-agy-xsec-a-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "clean third chunk",
                    ]
                },
            )
            prov = self._make_provider(harness, max_retries=0)
            try:
                with (
                    patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", return_value=None),
                ):
                    res_a, n_a, _ = _transcribe_wav_chunks(
                        wav_400s,
                        eff_asr=prov,
                        asr_ctx=sec_ctx,
                        floor_dbfs=-50.0,
                    )
                self.assertEqual(n_a, 3)
                self.assertIn("clean third chunk", res_a.text)
                prompts_a = harness.rpc_events("session/prompt")
                self.assertEqual([p["sid"] for p in prompts_a], ["sess-1", "sess-1", "sess-2"])
                closes_a = harness.rpc_events("session/close")
                self.assertTrue(any(c["sid"] == "sess-1" for c in closes_a))
            finally:
                prov.close()

        # Cancel right before chunk 2 after chunks 0+1 formed secret -> sess-1 already closed!
        with tempfile.TemporaryDirectory(prefix="avi-agy-xsec-b-") as td:
            harness = _FakeAgyHarness(
                Path(td),
                {
                    "replies": [
                        "token Bearer",
                        "eyJhbGciOiJIUzI1NiJ9.payloadvalue1234567890",
                        "after cancel",
                    ]
                },
            )
            prov = self._make_provider(harness, max_retries=0)
            tok_b = CancelToken()
            mp3_calls = [0]

            def _mp3_fail_then_cancel(*_a, **_kw):
                mp3_calls[0] += 1
                if mp3_calls[0] == 4:
                    tok_b.cancel("user_cancel")
                return None

            try:
                with (
                    patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", side_effect=_mp3_fail_then_cancel),
                ):
                    with self.assertRaises(OperationCancelled):
                        _transcribe_wav_chunks(
                            wav_400s,
                            eff_asr=prov,
                            asr_ctx=sec_ctx,
                            floor_dbfs=-50.0,
                            cancel_token=tok_b,
                        )
                self.assertTrue(any(c["sid"] == "sess-1" for c in harness.rpc_events("session/close")))
                self.assertEqual(len(prov._engine._threads), 0)
            finally:
                prov.close()

        # 5. Mixed empty + valid chunks: voiced empty middle chunk increments missed_chunks==1,
        #    while pure-silence middle chunk keeps missed_chunks==0.
        with tempfile.TemporaryDirectory(prefix="avi-agy-mixed-empty-") as td:
            harness = _FakeAgyHarness(Path(td), {"replies": ["第一段", "", "第三段"]})
            prov = self._make_provider(harness, max_retries=0)
            try:
                with (
                    patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", return_value=None),
                ):
                    res_v, n_v, _ = _transcribe_wav_chunks(
                        wav_400s,
                        eff_asr=prov,
                        asr_ctx=AsrContext(mode="agent", session_key="cli:me1"),
                        floor_dbfs=-50.0,
                    )
                self.assertEqual(n_v, 3)
                self.assertEqual(res_v.missed_chunks, 1)
                self.assertIn("第一段", res_v.text)
                self.assertIn("第三段", res_v.text)

                voiced_170s = struct.pack("<h", 1400) * (170 * 16000)
                silent_190s = b"\x00\x00" * (190 * 16000)
                voiced_40s = struct.pack("<h", 1400) * (40 * 16000)
                wav_400s_silent_mid = pack_pcm16_mono_wav(voiced_170s + silent_190s + voiced_40s)
                harness.state_path.unlink(missing_ok=True)
                with (
                    patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    patch("agent_voice_input.asr_base.encode_wav_to_mp3_bytes", return_value=None),
                ):
                    res_s, n_s, _ = _transcribe_wav_chunks(
                        wav_400s_silent_mid,
                        eff_asr=prov,
                        asr_ctx=AsrContext(mode="agent", session_key="cli:me2"),
                        floor_dbfs=-50.0,
                    )
                self.assertEqual(n_s, 3)
                self.assertEqual(res_s.missed_chunks, 0)
                self.assertIn("第一段", res_s.text)
                self.assertIn("第三段", res_s.text)
            finally:
                prov.close()


class _FakePlatform:
    def __init__(self, win: ForegroundWindow) -> None:
        self._win = win
        self.pasted: list[str] = []

    def get_foreground_window(self) -> ForegroundWindow:
        return self._win

    def paste_text(self, text: str, **kwargs) -> PasteOutcome:
        self.pasted.append(text)
        return PasteOutcome(pasted=True, status="pasted", clipboard_written=False)

    def show_hud(self, *args, **kwargs) -> None:
        pass

    def hide_hud(self) -> None:
        pass

    def close(self, deadline=None) -> None:
        pass


class TestAgyAudioPipelineAndCli(unittest.TestCase):
    def test_daemon_and_pipeline_single_hop_bypass_general_history_and_transcribe_reject(self) -> None:
        wav = _make_wav_bytes(0.4)
        with tempfile.TemporaryDirectory(prefix="avi-agy-pipe-") as td:
            root = Path(td)
            harness = _FakeAgyHarness(root, {"reply_text": "refined by agy audio"})
            cfg = Config(
                asr=AsrConfig(provider="agy"),
                refiner=RefinerConfig(provider="auto", fast=True),
            )
            creds = resolve_credentials(cfg, env=harness.env)
            asr_prov = create_asr_provider(cfg, creds, env=harness.env, runtime_dir=harness.runtime_dir)
            self.assertIsInstance(asr_prov, AgyAudioProvider)
            try:
                # 1. VoiceInputDaemon bypasses Stage 2 to NoopRefiner, marks key ready, shares ("agy", "", "") identity.
                win = ForegroundWindow(process="Notes", title="Scratch", hwnd=42, bundle_id="com.apple.Notes")
                plat = _FakePlatform(win)
                with patch("agent_voice_input.daemon.create_asr_provider", return_value=asr_prov):
                    d = VoiceInputDaemon(cfg, platform=plat, env=harness.env, runtime_dir=harness.runtime_dir)
                try:
                    self.assertIsInstance(d.refiner, NoopRefiner)
                    self.assertEqual(d._compute_recent_receiver_identity_locked(), ("agy", "", ""))
                    self.assertTrue(d._compute_asr_key_ready())
                finally:
                    d.close()

                # Re-create provider since daemon.close() closed it.
                asr_prov = create_asr_provider(cfg, creds, env=harness.env, runtime_dir=harness.runtime_dir)

                # 2. run_pipeline_once with asr_provider=None & refiner=None lets PRODUCTION code
                #    auto-construct AgyAudioProvider + NoopRefiner() bypass without calling create_refiner().
                with patch(
                    "agent_voice_input.daemon_pipeline.create_refiner",
                    side_effect=AssertionError("single-hop agy must bypass create_refiner"),
                ):
                    res = run_pipeline_once(
                        wav,
                        cfg=cfg,
                        asr_provider=None,
                        refiner=None,
                        origin_window=win,
                        env=harness.env,
                        runtime_dir=harness.runtime_dir,
                        creds=creds,
                        dry_run=True,
                    )
                self.assertTrue(res.ok)
                self.assertEqual(res.final_text, "refined by agy audio")
                self.assertIsNotNone(res.asr)
                assert res.asr is not None
                self.assertEqual(res.asr.provider, "agy")
                self.assertFalse(res.asr.used_fast)
                self.assertIsNotNone(res.refined)
                assert res.refined is not None
                self.assertEqual(res.refined.provider, "off")
                self.assertEqual(res.refined.used_fallback, "single_hop_passthrough")
                self.assertFalse(res.refined.used_fast)
                self.assertIsNone(res.inline_hotwords_apply)
            finally:
                asr_prov.close()

            # 3. transcribe API rejects single-hop asr.provider = "agy" with unsupported_asr_mode.
            res_tr = transcribe_audio(
                wav,
                "wav",
                env=harness.env,
                asr={"provider": "agy", "model": "gemini-helium"},
            )
            self.assertFalse(res_tr["ok"])
            self.assertEqual(res_tr["error_code"], "unsupported_asr_mode")

    def test_p2_3_oauth_keepalive_skips_local_cli_single_hop_bypass(self) -> None:
        """P2-3: Daemon idle ChatGPT OAuth keepalive must skip when local CLI single-hop bypassed Stage 2."""
        for asr_prov_name in ("agy", "codex-cli"):
            with tempfile.TemporaryDirectory(prefix=f"avi-p23-{asr_prov_name}-") as td:
                root = Path(td)
                harness = _FakeAgyHarness(root)
                _assert_env_hermetic(self, root, harness.env)
                auth_dir = resolve_oauth_auth_dir(harness.env)
                assert auth_dir is not None
                auth_dir.mkdir(parents=True, exist_ok=True)
                now = int(time.time())
                store_file = auth_dir / STORE_FILENAME
                store_file.write_text(
                    json.dumps(
                        {
                            "version": STORE_VERSION,
                            "active_profile": "default",
                            "profiles": {
                                "default": {
                                    "client_id": "oaiapp_test_1234",
                                    "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                                    "status": "connected",
                                    "access_token": "oauth-tok-test",
                                    "refresh_token": "rt-tok-test",
                                    "token_type": "Bearer",
                                    "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
                                    "expires_at": now + 3600,
                                    "earliest_refresh_at": now + 1800,
                                    "obtained_at": now,
                                    "refreshed_at": now,
                                    "account_sub": "sub-p23",
                                    "account_email": "p23@example.com",
                                }
                            },
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                harden_private_path(auth_dir, mode=0o700, is_dir=True)
                harden_private_path(store_file, mode=0o600, is_dir=False)

                cfg = Config(
                    asr=AsrConfig(provider=asr_prov_name),
                    refiner=RefinerConfig(provider="auto"),
                )
                win = ForegroundWindow(process="Notes", title="Scratch", hwnd=1, bundle_id="com.apple.Notes")
                plat = _FakePlatform(win)
                creds = resolve_credentials(cfg, env=harness.env)
                asr_stub = create_asr_provider(
                    cfg, creds, env=harness.env, runtime_dir=harness.runtime_dir
                )
                with patch("agent_voice_input.daemon.create_asr_provider", return_value=asr_stub):
                    d = VoiceInputDaemon(
                        cfg,
                        platform=plat,
                        env=harness.env,
                        runtime_dir=harness.runtime_dir,
                    )
                try:
                    self.assertIsInstance(d.refiner, NoopRefiner)
                    with patch(
                        "agent_voice_input.daemon.maybe_keepalive_refresh",
                        side_effect=AssertionError("keepalive must not run when Stage 2 is bypassed"),
                    ) as m_ka:
                        self.assertFalse(d._maybe_oauth_keepalive(force=True))
                        m_ka.assert_not_called()
                finally:
                    d.close()

    def test_p1_5_fixture_env_strictly_hermetic_cross_platform(self) -> None:
        """P1-5: Verify isolated env never inherits host PATH or Windows/POSIX user data directories."""
        with tempfile.TemporaryDirectory(prefix="avi-p15-iso-") as td:
            root = Path(td)
            harness = _FakeAgyHarness(root)
            _assert_env_hermetic(self, root, harness.env)
            for key in ("AGENT_VOICE_INPUT_HOME", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
                self.assertIn(key, harness.env)
                self.assertTrue(
                    Path(harness.env[key]).resolve().is_relative_to(root.resolve()),
                    f"{key}={harness.env[key]} escaped {root}",
                )
            self.assertTrue(
                Path(harness.env["PATH"]).resolve().is_relative_to(root.resolve()),
                f"PATH={harness.env['PATH']} leaked host PATH",
            )

    def test_cli_doctor_ping_setup_and_unready_warnings(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-agy-cli-") as td:
            root = Path(td)
            harness = _FakeAgyHarness(root)
            cfg = Config(asr=AsrConfig(provider="agy"), refiner=RefinerConfig(fast=True))
            creds = resolve_credentials(cfg, env=harness.env)

            # 1. doctor --ping: zero-inference audio probe (fast=False, zero session/prompt, destroys ephemeral iso dir).
            st_ok = explain_pipeline_selection(cfg, creds, env=harness.env)
            iso_parent = harness.runtime_dir / "agy-refiner" / "iso"
            ping_status, _ping_ms, ping_detail = cli_ping._probe_stage_ping(
                stage="asr",
                provider="agy",
                cfg=cfg,
                creds=creds,
                env=harness.env,
                base_url="",
                transport=None,
                cache={},
                timeout_sec=15.0,
                target_model=cfg.asr.effective_model("agy"),
                allow_inference=True,
            )
            self.assertEqual(ping_status, "OK", ping_detail)
            self.assertIn("gemini-helium", ping_detail)
            self.assertEqual(len(harness.rpc_events("session/prompt")), 0)
            self.assertEqual(len(harness.rpc_events("session/new")), 1)
            self.assertEqual(len(harness.rpc_events("session/close")), 1)
            if iso_parent.exists():
                leftover_dirs = [p for p in iso_parent.iterdir() if p.is_dir()]
                self.assertEqual(leftover_dirs, [])

            # Ping failure when promptCapabilities.audio=False.
            harness.set_cfg({"prompt_audio_cap": False})
            fail_status, _fail_ms, fail_detail = cli_ping._probe_stage_ping(
                stage="asr",
                provider="agy",
                cfg=cfg,
                creds=creds,
                env=harness.env,
                base_url="",
                transport=None,
                cache={},
                timeout_sec=15.0,
                target_model=cfg.asr.effective_model("agy"),
                allow_inference=False,
            )
            self.assertEqual(fail_status, "FAIL")
            self.assertIn("1.6.7", fail_detail)

            # Ping failure on unsupported model (Claude).
            harness.set_cfg({})
            cfg_bad_mod = Config(asr=AsrConfig(provider="agy", model="claude-opus-4-6"))
            bad_status, _bad_ms, bad_detail = cli_ping._probe_stage_ping(
                stage="asr",
                provider="agy",
                cfg=cfg_bad_mod,
                creds=creds,
                env=harness.env,
                base_url="",
                transport=None,
                cache={},
                timeout_sec=15.0,
                target_model="claude-opus-4-6",
            )
            self.assertEqual(bad_status, "FAIL")
            self.assertIn("unsupported agy audio model", bad_detail)

            # 2. doctor & doctor --ping JSON checks (hermetic, skipping host shim/ffmpeg checks).
            doc_home = root / "doc-home"
            doc_env = _make_isolated_env(
                root,
                agy_bin=harness.bin_path,
                runtime_dir=harness.runtime_dir,
                app_home=doc_home,
            )
            _assert_env_hermetic(self, root, doc_env)
            doc_buf = io.StringIO()
            with (
                patch("sys.stdout", doc_buf),
                patch.object(cli_doctor, "_doctor_check_platform", lambda _st: None),
                patch.object(cli_doctor, "_doctor_check_env_and_ffmpeg", lambda st: setattr(st, "ffmpeg_ok", True)),
            ):
                rc_doc = cli_doctor._cmd_doctor(cfg, doc_env, as_json=True, ping=True)
            self.assertEqual(rc_doc, 0, doc_buf.getvalue())
            doc_data = json.loads(doc_buf.getvalue())
            self.assertTrue(doc_data["ok"])
            self.assertEqual(doc_data["pipeline"]["asr"]["provider"], "agy")
            self.assertTrue(doc_data["pipeline"]["asr"]["ready"])
            self.assertTrue(doc_data["pipeline"]["refiner"]["bypassed"])
            self.assertEqual(doc_data["ping"]["asr"]["status"], "OK")

            # Missing agy in doctor
            doc_buf_miss = io.StringIO()
            with (
                patch("sys.stdout", doc_buf_miss),
                patch.object(cli_doctor, "_doctor_check_platform", lambda _st: None),
                patch.object(cli_doctor, "_doctor_check_env_and_ffmpeg", lambda st: setattr(st, "ffmpeg_ok", True)),
                patch("agent_voice_input.config.inspect_agy_bin", return_value=(None, "")),
            ):
                rc_miss = cli_doctor._cmd_doctor(cfg, doc_env, as_json=True, ping=False)
            self.assertNotEqual(rc_miss, 0)
            doc_miss = json.loads(doc_buf_miss.getvalue())
            self.assertFalse(doc_miss["ok"])
            self.assertFalse(doc_miss["asr"]["ready"])
            self.assertFalse(doc_miss["pipeline"]["asr"]["ready"])

            # Unsafe AGY_BIN in doctor
            doc_buf_unsafe = io.StringIO()
            unsafe_env = {**doc_env, "AGY_BIN": "rel/agy"}
            with (
                patch("sys.stdout", doc_buf_unsafe),
                patch.object(cli_doctor, "_doctor_check_platform", lambda _st: None),
                patch.object(cli_doctor, "_doctor_check_env_and_ffmpeg", lambda st: setattr(st, "ffmpeg_ok", True)),
                patch(
                    "agent_voice_input.config.inspect_agy_bin",
                    return_value=(None, "relative AGY_BIN path not allowed"),
                ),
            ):
                rc_unsafe = cli_doctor._cmd_doctor(cfg, unsafe_env, as_json=True, ping=False)
            self.assertNotEqual(rc_unsafe, 0)
            doc_unsafe = json.loads(doc_buf_unsafe.getvalue())
            self.assertFalse(doc_unsafe["ok"])
            self.assertFalse(doc_unsafe["pipeline"]["asr"]["ready"])
            self.assertIn("AGY_BIN", doc_unsafe["pipeline"]["asr"]["reason"])

            self.assertIn(
                "agy login",
                cli_doctor._ping_failure_fix_hint(
                    "authentication required", provider="agy", env=harness.env, cfg=cfg, stage="asr"
                )
                or "",
            )
            self.assertIn(
                "1.6.7",
                cli_doctor._ping_failure_fix_hint(
                    "upgrade to agy >= 1.6.7", provider="agy", env=harness.env, cfg=cfg, stage="asr"
                )
                or "",
            )
            self.assertIn(
                "[asr].model",
                cli_doctor._ping_failure_fix_hint(
                    "unknown agy audio model", provider="agy", env=harness.env, cfg=cfg, stage="asr"
                )
                or "",
            )

            # 3. cli_common pipeline formatting & cli_run unready warning.
            miss_env = _make_isolated_env(root, runtime_dir=harness.runtime_dir)
            _assert_env_hermetic(self, root, miss_env)
            with patch("agent_voice_input.config.inspect_agy_bin", return_value=(None, "")):
                st_miss = explain_pipeline_selection(cfg, creds, env=miss_env)
            rows = cli_common._format_pipeline_rows(
                {
                    "asr": {
                        "provider": "agy",
                        "model": "gemini-helium",
                        "ready": True,
                        "single_hop": True,
                        "reason": "local agy CLI found",
                    },
                    "refiner": {"provider": "off", "bypassed": True, "ready": True, "reason": "skipped"},
                }
            )
            self.assertTrue(any("agy" in r and "gemini-helium" in r for r in rows))
            self.assertTrue(any("bypassed" in r and "single-hop" in r for r in rows))
            warn_txt = cli_run._format_start_unready_asr_warning(cfg, miss_env, st_miss)
            self.assertIn("agy", warn_txt)

            # 4. cli_setup: init --asr agy & default unready onboarding tip (strictly isolated env & PATH).
            home_init = root / "init-home"
            env_init = _make_isolated_env(
                root,
                agy_bin=harness.bin_path,
                runtime_dir=harness.runtime_dir,
                app_home=home_init,
            )
            _assert_env_hermetic(self, root, env_init)
            out_buf = io.StringIO()
            with patch.dict(os.environ, env_init, clear=True), patch("sys.stdout", out_buf):
                rc = cli.main(["init", "--asr", "agy", "--no-setup-hotkey"])
            self.assertEqual(rc, 0)
            init_out = out_buf.getvalue()
            self.assertIn("agy", init_out)
            self.assertIn('provider = "agy"', (home_init / "config.toml").read_text(encoding="utf-8"))

            # Default unready init with agy available mentions zero-API-key `init --asr agy` once (no host codex probe).
            home_def = root / "init-default"
            env_def = _make_isolated_env(
                root,
                agy_bin=harness.bin_path,
                runtime_dir=harness.runtime_dir,
                app_home=home_def,
            )
            _assert_env_hermetic(self, root, env_def)
            out_def = io.StringIO()
            with (
                patch.dict(os.environ, env_def, clear=True),
                patch("sys.stdout", out_def),
                patch("agent_voice_input.refiner_codex_cli.resolve_codex_cli_status", return_value=None),
            ):
                rc_def = cli.main(["init", "--no-setup-hotkey"])
            self.assertEqual(rc_def, 0)
            txt_def = out_def.getvalue()
            self.assertEqual(txt_def.count("local 'agy' CLI detected"), 1, txt_def)
            self.assertIn('[asr] provider = "agy"', txt_def)

    def test_single_hop_predicate_convergence_preserves_orthogonal_semantics(self) -> None:
        from types import SimpleNamespace
        from agent_voice_input.config import Config, RefinerConfig
        from agent_voice_input.daemon_pipeline import (
            _is_codex_cli_single_hop_asr,
            _is_local_cli_single_hop_asr,
            _is_single_hop_asr_provider,
            _resolve_local_cli_single_hop_provider,
        )

        cfg_default = Config()
        cfg_forced = Config(refiner=RefinerConfig(force_on_single_hop=True))

        codex_sh = SimpleNamespace(provider_name="codex-cli", single_hop=True)
        agy_sh = SimpleNamespace(provider_name=" AGY ", single_hop=True)
        cloud_sh = SimpleNamespace(provider_name="gemini", single_hop=True)
        non_sh_codex = SimpleNamespace(provider_name="codex-cli", single_hop=False)
        plain_asr = SimpleNamespace(provider_name="openrouter", single_hop=False)

        # 1. Provider capability predicate (independent of force_on_single_hop)
        self.assertTrue(_is_single_hop_asr_provider(codex_sh))
        self.assertTrue(_is_single_hop_asr_provider(agy_sh))
        self.assertTrue(_is_single_hop_asr_provider(cloud_sh))
        self.assertFalse(_is_single_hop_asr_provider(non_sh_codex))
        self.assertFalse(_is_single_hop_asr_provider(plain_asr))

        # 2. Shared local-CLI single-hop resolver & orthogonal local-CLI vs codex-cli predicates
        self.assertEqual(_resolve_local_cli_single_hop_provider(cfg_default, codex_sh), "codex-cli")
        self.assertTrue(_is_local_cli_single_hop_asr(cfg_default, codex_sh))
        self.assertTrue(_is_codex_cli_single_hop_asr(cfg_default, codex_sh))

        self.assertEqual(_resolve_local_cli_single_hop_provider(cfg_default, agy_sh), "agy")
        self.assertTrue(_is_local_cli_single_hop_asr(cfg_default, agy_sh))
        self.assertFalse(_is_codex_cli_single_hop_asr(cfg_default, agy_sh))

        self.assertEqual(_resolve_local_cli_single_hop_provider(cfg_default, cloud_sh), "")
        self.assertFalse(_is_local_cli_single_hop_asr(cfg_default, cloud_sh))
        self.assertFalse(_is_codex_cli_single_hop_asr(cfg_default, cloud_sh))

        self.assertEqual(_resolve_local_cli_single_hop_provider(cfg_default, non_sh_codex), "")
        self.assertFalse(_is_local_cli_single_hop_asr(cfg_default, non_sh_codex))
        self.assertFalse(_is_codex_cli_single_hop_asr(cfg_default, non_sh_codex))

        # 3. force_on_single_hop disables local-CLI single-hop bypass uniformly
        self.assertEqual(_resolve_local_cli_single_hop_provider(cfg_forced, codex_sh), "")
        self.assertFalse(_is_local_cli_single_hop_asr(cfg_forced, codex_sh))
        self.assertFalse(_is_codex_cli_single_hop_asr(cfg_forced, codex_sh))
        self.assertFalse(_is_local_cli_single_hop_asr(cfg_forced, agy_sh))

        # 4. Pre-instantiation resolved_asr_provider fallback
        self.assertTrue(_is_local_cli_single_hop_asr(cfg_default, None, resolved_asr_provider="codex-cli"))
        self.assertTrue(_is_codex_cli_single_hop_asr(cfg_default, None, resolved_asr_provider="codex-cli"))
        self.assertTrue(_is_local_cli_single_hop_asr(cfg_default, None, resolved_asr_provider="agy"))
        self.assertFalse(_is_codex_cli_single_hop_asr(cfg_default, None, resolved_asr_provider="agy"))
        self.assertFalse(_is_local_cli_single_hop_asr(cfg_default, None, resolved_asr_provider="gemini"))
        self.assertFalse(_is_local_cli_single_hop_asr(cfg_default, None, resolved_asr_provider=""))

    def test_agy_single_hop_daemon_multi_turn_rotation_cancel_retry_copy_last_and_restart_two_stage_history(
        self,
    ) -> None:
        """G2: Single-hop agy daemon multi-turn reuse/8-turn rotation/.user_uploaded/ cleanup/cancel/retry/copy-last,
        followed by config-restart switch to two-stage agy refiner seamlessly inheriting persisted general_history.
        """
        from agent_voice_input.asr_base import BaseAsrProvider

        wav = _make_wav_bytes(0.4)
        wav_turn11 = _make_wav_bytes(0.6)
        self.assertNotEqual(wav, wav_turn11)
        now = [2000.0]

        def _clock() -> float:
            return now[0]

        class _JourneyPlatform:
            def __init__(self, win: ForegroundWindow) -> None:
                self._win = win
                self.pasted: list[str] = []
                self.clipboard_only: list[str] = []

            def is_shim_ok(self) -> bool:
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return self._win

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.process) else self._win

            def deliver_text(self, text: str, **kwargs) -> PasteOutcome:
                if kwargs.get("clipboard_only"):
                    self.clipboard_only.append(text)
                    return PasteOutcome(False, True, "clipboard_only", self._win.process, used_clipboard_paste=False)
                self.pasted.append(text)
                return PasteOutcome(True, True, "ok", self._win.process, used_clipboard_paste=True)

            def hud(self, *args, **kwargs) -> None:
                pass

            def beep(self, *args, **kwargs) -> None:
                pass

            def close(self, deadline=None) -> None:
                del deadline

        def _enqueue_and_wait(
            daemon: VoiceInputDaemon,
            raw_wav: bytes,
            *,
            seq_id: int,
            win: ForegroundWindow,
            audio_source: str = "live",
        ) -> _QueuedUtterance:
            task = _QueuedUtterance(
                seq_id=seq_id,
                raw_wav=raw_wav,
                audio_source=audio_source,
                origin_win=win,
                enqueued_ts=daemon.clock_fn(),
                cancel_token=CancelToken(),
            )
            with daemon._commit_cv:
                daemon._enqueue_utterance_locked(task)
                done = daemon._commit_cv.wait_for(lambda: task.commit_done, timeout=15.0)
            self.assertTrue(done, f"daemon turn seq_id={seq_id} timed out")
            with daemon._hud_lock:
                pass
            return task

        with tempfile.TemporaryDirectory(prefix="avi-g2-agy-journey-") as td:
            root = Path(td)
            replies = [f"sh-turn-{i}" for i in range(1, _AGY_AUDIO_MAX_TURNS + 2)]
            block_marker = root / "turn10_blocked.json"
            harness = _FakeAgyHarness(
                root,
                {
                    "replies": replies,
                    "per_prompt_overrides": {
                        "10": {"prompt_block_marker_path": str(block_marker)},
                        "11": {"auth_error": True},
                    },
                },
            )
            _assert_env_hermetic(self, root, harness.env)
            win = ForegroundWindow(process="Notes", title="Scratch", hwnd=42, bundle_id="com.apple.Notes")

            # --- Phase 1: Single-hop agy VoiceInputDaemon ---
            cfg_sh = Config(
                asr=AsrConfig(provider="agy"),
                refiner=RefinerConfig(
                    provider="auto",
                    general_history=GeneralHistoryConfig(enabled=True, scope="global", persist="always"),
                ),
            )
            creds_sh = resolve_credentials(cfg_sh, env=harness.env)
            plat1 = _JourneyPlatform(win)
            asr_sh = create_asr_provider(cfg_sh, creds_sh, env=harness.env, runtime_dir=harness.runtime_dir)
            self.assertIsInstance(asr_sh, AgyAudioProvider)
            asr_sh.clock_fn = _clock
            asr_sh._engine.clock_fn = _clock
            asr_sh._engine.wall_clock_fn = _clock

            d1 = VoiceInputDaemon(
                cfg_sh,
                platform=plat1,
                asr_provider=asr_sh,
                env=harness.env,
                runtime_dir=harness.runtime_dir,
                clock_fn=_clock,
                paste_settle_sec=0.0,
            )
            iso_root_1: Path | None = None
            try:
                self.assertIsInstance(d1.refiner, NoopRefiner)
                self.assertTrue(d1._startup_general_history_after_lock())

                # Turns 1..9: turns 1..8 reuse same :audio session with per-turn .user_uploaded/ cleanup;
                # turn 8 triggers 8-turn rotation & hot-clean; turn 9 opens sess-2 on the same warm worker.
                for idx in range(1, _AGY_AUDIO_MAX_TURNS + 2):
                    now[0] += 5.0
                    _enqueue_and_wait(d1, wav, seq_id=idx, win=win)
                    self.assertEqual(plat1.pasted[-1], f"sh-turn-{idx}")
                    p_ev = harness.rpc_events("session/prompt")[-1]
                    up_dir = Path(p_ev["uploaded_dir"])
                    if idx < _AGY_AUDIO_MAX_TURNS:
                        self.assertTrue(up_dir.is_dir())
                        self.assertEqual(list(up_dir.iterdir()), [])
                    elif idx == _AGY_AUDIO_MAX_TURNS:
                        self.assertFalse(up_dir.exists())

                p_evs_9 = harness.rpc_events("session/prompt")
                self.assertEqual(len({e["sid"] for e in p_evs_9[:_AGY_AUDIO_MAX_TURNS]}), 1)
                self.assertNotEqual(p_evs_9[_AGY_AUDIO_MAX_TURNS]["sid"], p_evs_9[0]["sid"])
                self.assertEqual(len(harness.rpc_events("session/close")), 1)
                self.assertEqual(len(harness.spawns()), 1)
                # Turn 9 cold-seeded <personal_dictation_log> with earlier single-hop turns!
                t9_text = "\n".join(str(it.get("text") or "") for it in p_evs_9[8]["items"] if it.get("type") == "text")
                self.assertIn("<personal_dictation_log", t9_text)
                self.assertIn("sh-turn-1", t9_text)

                # Snapshot persisted general/history.json & in-memory revision after turn 9
                hist_path = harness.app_home / "general" / "history.json"
                self.assertTrue(hist_path.is_file(), "turn 9 must have persisted general/history.json")
                rev_after_9 = d1.general_history.revision
                self.assertEqual(rev_after_9, 9)
                hist_bytes_after_9 = hist_path.read_bytes()

                # Turn 10: real in-flight cancel via deterministic block marker -> wait for task10.finalize_done
                # (avoiding 2s control wait race before WAV stash & last_result publish), history strictly unchanged
                now[0] += 5.0
                task10 = _QueuedUtterance(
                    seq_id=10,
                    raw_wav=wav,
                    audio_source="live",
                    origin_win=win,
                    enqueued_ts=_clock(),
                    cancel_token=CancelToken(),
                )
                with d1._commit_cv:
                    d1._enqueue_utterance_locked(task10)
                wait_dl = time.monotonic() + 10.0
                while time.monotonic() < wait_dl and not block_marker.is_file():
                    time.sleep(0.01)
                self.assertTrue(block_marker.is_file(), "turn 10 never reached fake agy session/prompt")
                cancel_resp = d1.handle_control({"cmd": "cancel"})
                self.assertTrue(cancel_resp.get("ok"), cancel_resp)
                with d1._commit_cv:
                    self.assertTrue(d1._commit_cv.wait_for(lambda: task10.finalize_done, timeout=15.0))
                self.assertEqual((d1.last_result or {}).get("seq_id"), 10)
                self.assertEqual((d1.last_result or {}).get("skipped_reason"), "cancelled")
                failed_after_cancel = list_failed_audios(harness.runtime_dir)
                self.assertEqual(len(failed_after_cancel), 1)
                turn10_stashed = failed_after_cancel[0]
                turn10_stashed_size = turn10_stashed.stat().st_size
                self.assertEqual(turn10_stashed_size, len(wav))
                failed_after_cancel_set = set(failed_after_cancel)
                self.assertEqual(len(plat1.pasted), 9)
                self.assertEqual(d1.general_history.revision, rev_after_9)
                self.assertEqual(hist_path.read_bytes(), hist_bytes_after_9)

                # Turn 11: real ACP session/prompt auth error with distinct 0.6s WAV -> stashed & NOT committed to history
                prompts_before_11 = len(harness.rpc_events("session/prompt"))
                now[0] += 5.0
                _enqueue_and_wait(d1, wav_turn11, seq_id=11, win=win)
                self.assertEqual((d1.last_result or {}).get("seq_id"), 11)
                self.assertFalse((d1.last_result or {}).get("ok"))
                p_evs_11 = harness.rpc_events("session/prompt")
                self.assertEqual(len(p_evs_11), prompts_before_11 + 1)
                t11_audio_items = [it for it in p_evs_11[-1]["items"] if it.get("type") == "audio"]
                self.assertEqual(len(t11_audio_items), 1)
                self.assertIn("agy login", str((d1.last_result or {}).get("error") or "").lower())
                self.assertEqual(len(plat1.pasted), 9)
                self.assertEqual(d1.general_history.revision, rev_after_9)
                self.assertEqual(hist_path.read_bytes(), hist_bytes_after_9)
                failed_after_err = list_failed_audios(harness.runtime_dir)
                new_turn11_wavs = [p for p in failed_after_err if p not in failed_after_cancel_set]
                self.assertEqual(len(new_turn11_wavs), 1)
                turn11_stashed = new_turn11_wavs[0]
                turn11_stashed_size = turn11_stashed.stat().st_size
                self.assertEqual(turn11_stashed_size, len(wav_turn11))
                self.assertGreater(turn11_stashed_size, turn10_stashed_size)
                self.assertEqual(t11_audio_items[0]["decoded_len"], turn11_stashed_size)

                # copy-last 1 recovers latest delivered turn ("sh-turn-9") without shifting onto cancelled/failed turns
                cl_resp = d1.handle_control({"cmd": "copy_last", "index": 1})
                self.assertTrue(cl_resp.get("ok"), cl_resp)
                self.assertEqual(plat1.clipboard_only, ["sh-turn-9"])

                # retry specifically the turn 11 stashed failed WAV after auth error clears -> recovers cleanly via single-hop agy
                prompts_before_retry = len(harness.rpc_events("session/prompt"))
                harness.set_cfg({"reply_text": "sh-retry-recovered"})
                retry_res = run_pipeline_once(
                    turn11_stashed,
                    cfg=cfg_sh,
                    asr_provider=d1.asr_provider,
                    refiner=d1.refiner,
                    origin_window=win,
                    env=harness.env,
                    runtime_dir=harness.runtime_dir,
                    creds=creds_sh,
                    audio_source="retry",
                    dry_run=True,
                )
                self.assertTrue(retry_res.ok)
                self.assertEqual(retry_res.final_text, "sh-retry-recovered")
                p_evs_retry = harness.rpc_events("session/prompt")
                self.assertEqual(len(p_evs_retry), prompts_before_retry + 1)
                retry_audio_items = [it for it in p_evs_retry[-1]["items"] if it.get("type") == "audio"]
                self.assertEqual(len(retry_audio_items), 1)
                self.assertEqual(retry_audio_items[0]["decoded_len"], turn11_stashed_size)
                self.assertNotEqual(retry_audio_items[0]["decoded_len"], turn10_stashed_size)
                self.assertEqual(d1.general_history.revision, rev_after_9)
                self.assertEqual(hist_path.read_bytes(), hist_bytes_after_9)

                iso_root_1 = asr_sh._engine._get_iso_root()
            finally:
                d1.close()

            if iso_root_1 is not None:
                self.assertFalse(iso_root_1.exists())

            self.assertTrue(hist_path.is_file(), "single-hop agy must persist general/history.json")
            self.assertEqual(hist_path.read_bytes(), hist_bytes_after_9)
            persisted_raw = hist_bytes_after_9.decode("utf-8")
            self.assertIn("sh-turn-1", persisted_raw)
            self.assertIn("sh-turn-9", persisted_raw)
            self.assertNotIn("sh-retry-recovered", persisted_raw)

            # --- Phase 2: Config-restart switch to two-stage (stub Stage 1 ASR + real AgyRefiner) ---
            class _StubTwoStageAsr(BaseAsrProvider):
                provider_name = "openrouter"

                def __init__(self) -> None:
                    pass

                def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **kwargs) -> AsrResult:
                    del wav_bytes, context, kwargs
                    return AsrResult(text="two stage raw draft", provider="openrouter", model="stt-stub", latency_ms=5)

            harness.set_cfg({"write_uploaded_file": False, "reply_text": "two-stage-refined-final"})
            cfg_2stage = Config(
                asr=AsrConfig(provider="openrouter"),
                refiner=RefinerConfig(
                    provider="agy",
                    general_history=GeneralHistoryConfig(enabled=True, scope="global", persist="always"),
                ),
            )
            creds_2stage = resolve_credentials(cfg_2stage, env=harness.env)
            plat2 = _JourneyPlatform(win)
            ref_agy = AgyRefiner(
                cfg_2stage,
                creds_2stage,
                env=harness.env,
                runtime_dir=harness.runtime_dir,
                clock_fn=_clock,
                wall_clock_fn=_clock,
            )
            d2 = VoiceInputDaemon(
                cfg_2stage,
                platform=plat2,
                asr_provider=_StubTwoStageAsr(),
                refiner=ref_agy,
                env=harness.env,
                runtime_dir=harness.runtime_dir,
                clock_fn=_clock,
                paste_settle_sec=0.0,
            )
            try:
                self.assertEqual(d2._compute_recent_receiver_identity_locked(), ("agy", "", ""))
                self.assertTrue(d2._startup_general_history_after_lock())
                loaded_chunks = d2.general_history.snapshot(process=win.process, bundle_id=win.bundle_id)
                loaded_txt = "\n".join(loaded_chunks)
                self.assertIn("sh-turn-1", loaded_txt)
                self.assertIn("sh-turn-9", loaded_txt)

                prompts_before_2stage = len(harness.rpc_events("session/prompt"))
                now[0] += 5.0
                _enqueue_and_wait(d2, wav, seq_id=1, win=win)
                self.assertEqual(plat2.pasted, ["two-stage-refined-final"])

                p_evs_after = harness.rpc_events("session/prompt")
                self.assertEqual(len(p_evs_after), prompts_before_2stage + 1)
                stage2_prompt_text = "\n".join(
                    str(it.get("text") or "")
                    for it in p_evs_after[-1]["items"]
                    if it.get("type") == "text"
                )
                self.assertIn("<personal_dictation_log", stage2_prompt_text)
                self.assertIn("sh-turn-1", stage2_prompt_text)
            finally:
                d2.close()

            final_persisted = hist_path.read_text(encoding="utf-8")
            self.assertIn("sh-turn-1", final_persisted)
            self.assertIn("two-stage-refined-final", final_persisted)


if __name__ == "__main__":
    unittest.main()
