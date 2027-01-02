"""Offline unit tests for explicit ``refiner.provider = 'agy'`` (local AGY ACP zero-tool refiner)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input import _os_compat, _remote_probe, cli, hud, prompts  # noqa: E402
from agent_voice_input import cli_doctor  # noqa: E402
from agent_voice_input import cli_ping  # noqa: E402
from agent_voice_input import cli_setup  # noqa: E402
from agent_voice_input._vendor.py_zerokit import file_lock as _zerokit_file_lock  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    DEFAULT_REFINER_EFFORTS,
    DEFAULT_REFINER_MODELS,
    REFINER_AUTO_PRIORITY,
    VALID_REFINER_PROVIDERS,
    Config,
    ConfigError,
    RefinerConfig,
    explain_pipeline_selection,
    find_agy_bin,
    load_config,
    resolve_credentials,
    select_refiner_provider,
)
from agent_voice_input.daemon_pipeline import PipelineResult, build_pipeline_summary  # noqa: E402
from agent_voice_input.http_transport import HttpResponse  # noqa: E402
from agent_voice_input.diagnose import (  # noqa: E402
    _DIAG_NUMERIC_FIELDS,
    diagnose_record_flags,
)
from agent_voice_input.http_transport import CancelToken  # noqa: E402
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.refiner import create_refiner  # noqa: E402
from agent_voice_input.refiner_agy import (  # noqa: E402
    _AGY_ENV_KEEP,
    _AGY_HEAD_CUT_OMITTED_MARKER,
    _AGY_HOT_CLEANUP_MAX_SEC,
    _AGY_HOT_CLEANUP_MIN_BUDGET_SEC,
    _AGY_IDLE_TTL_SEC,
    _AGY_ISO_APP_DIR_NAME,
    _AGY_ISO_DIR_RE,
    _AGY_ISO_LEGACY_LOCK_NAME,
    _AGY_ISO_LOCK_SUFFIX,
    _AGY_ISO_MGR_LOCK_NAME,
    _AGY_MAX_PROMPT_BYTES,
    _AGY_MIN_HEAD_CUT_BODY_BYTES,
    _AGY_OAUTH_TOKEN_NAME,
    _AGY_PROMPT_PREFIX,
    _AGY_SESSION_REF_PREFIX,
    AgyRefiner,
    _AgyRpcError,
    _BgStopEntry,
    _agy_child_env,
    _agy_convert_usage,
    _agy_extract_model_version,
    _agy_final_block_candidates,
    _agy_fit_full_prompt,
    _agy_head_cut_reference_block,
    _agy_is_safe_session_id,
    _agy_is_unsupported_iso_flags_stderr,
    _agy_match_effort,
    _agy_match_model,
    _agy_replace_task_reminder,
    _agy_safe_model_label,
    _agy_select_reject_option_id,
    _agy_should_use_fidelity_reminder,
    _agy_supports_session_close,
    _agy_supports_system_prompt_append,
    _allocate_iso_dir,
    _cleanup_orphan_iso_dirs,
    _cold_clean_iso_app_dir,
    _compute_agy_context_delta,
    _destroy_iso_dir,
    _hot_clean_session_files,
    _remove_isolated_oauth_token,
)
from agent_voice_input.refiner_core import (  # noqa: E402
    NoopRefiner,
    _agy_group_alive,
    _is_protocol_block_echo,
    build_final_refiner_block,
    format_prior_session_reference_chunk,
    format_session_reference_chunk,
)
from tests._win_test_helpers import (  # noqa: E402
    assert_private_dir_mode,
    assert_private_file_mode,
    write_fake_python_cli,
)


FAKE_AGY_SCRIPT = textwrap.dedent(
    """\
    #!{python}
    import json
    import os
    import signal
    import sys
    import time

    log_path = os.environ.get("AGY_TEST_LOG", "")
    state_path = os.environ.get("AGY_TEST_STATE", "")
    scenario = os.environ.get("AGY_TEST_SCENARIO", "normal")
    _worker_pid = os.getppid() if os.name == "nt" else os.getpid()

    def _log(entry):
        if not log_path:
            return
        payload = (json.dumps(entry, ensure_ascii=False) + "\\n").encode("utf-8")
        with open(log_path, "ab") as fh:
            fh.write(payload)
            fh.flush()

    def _load_state():
        if state_path and os.path.exists(state_path):
            with open(state_path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        return {{"calls": 0, "prompts": 0, "sess_seq": 0, "sessions": {{}}}}

    def _save_state(st):
        if not state_path:
            return
        tmp_path = state_path + "." + str(os.getpid()) + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        os.replace(tmp_path, state_path)

    def _send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    st = _load_state()
    st["calls"] = st.get("calls", 0) + 1
    call_idx = st["calls"]
    _save_state(st)

    _log({{
        "event": "spawn",
        "pid": _worker_pid,
        "call_idx": call_idx,
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "env_keys": sorted(os.environ.keys()),
    }})

    _iso_gemini_dir = ""
    _iso_app_dir_name = ""
    for _i, _a in enumerate(sys.argv[1:]):
        if _a == "--gemini-dir" and _i + 2 < len(sys.argv):
            _iso_gemini_dir = sys.argv[_i + 2]
        elif _a == "--app-data-dir" and _i + 2 < len(sys.argv):
            _iso_app_dir_name = sys.argv[_i + 2]
    _iso_app_path = (
        os.path.join(_iso_gemini_dir, _iso_app_dir_name)
        if (_iso_gemini_dir and _iso_app_dir_name)
        else ""
    )

    if scenario == "old_agy_unknown_flag":
        sys.stderr.write("Error: unknown flag: --gemini-dir\\n")
        sys.stderr.flush()
        sys.exit(2)

    if scenario == "old_agy_unknown_flag_app_data":
        sys.stderr.write("flag provided but not defined: -app-data-dir\\n")
        sys.stderr.flush()
        sys.exit(2)

    if scenario == "exit_fail_first" and call_idx == 1:
        sys.stderr.write("AGY_ERROR: {{\\"code\\": 503, \\"message\\": \\"transient upstream\\"}}\\n")
        sys.stderr.flush()
        sys.exit(3)

    if scenario == "ping_fail":
        sys.stderr.write("init failed\\n")
        sys.stderr.flush()
        sys.exit(2)

    if scenario == "print_timeout":
        sys.stderr.write("print timeout after 30s with turn in progress\\n")
        sys.stderr.flush()
        sys.exit(1)

    _env_models = os.environ.get("AGY_TEST_MODELS", "").strip()
    if _env_models:
        model_options = [{{"value": m, "name": m}} for m in json.loads(_env_models)]
    else:
        model_options = [
            {{"value": "gemini-helium", "name": "Gemini Helium"}},
            {{"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"}},
            {{"value": "gemini-4-carbon", "name": "Gemini 4 Carbon"}},
            {{"value": "gpt-oss-120b-medium", "name": "Fixed Medium"}},
        ]
    tl_options = [
        {{"value": "low", "name": "Low"}},
        {{"value": "medium", "name": "Medium"}},
        {{"value": "high", "name": "High"}},
        {{"value": "xhigh", "name": "Extra High"}},
    ]
    sessions_cfg = {{}}

    def _cfg_opts(sid):
        cur_model, cur_tl = sessions_cfg.get(sid, ("gemini-4-carbon", "high"))
        opts = [
            {{"id": "model", "currentValue": cur_model, "options": model_options}},
        ]
        if cur_model != "gpt-oss-120b-medium":
            opts.append({{"id": "thought_level", "currentValue": cur_tl, "options": tl_options}})
        return opts

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {{}}
        prompt_idx = 0
        if method == "session/prompt":
            st = _load_state()
            st["prompts"] = st.get("prompts", 0) + 1
            prompt_idx = st["prompts"]
            _save_state(st)
        _log({{"event": "rpc", "pid": _worker_pid, "call_idx": call_idx, "method": method, "params": params}})

        if method == "initialize":
            if scenario == "init_fail_on_call2" and call_idx == 2:
                sys.stderr.write('AGY_ERROR: {{"code": 503, "message": "transient init failure"}}\\n')
                sys.stderr.flush()
                sys.exit(3)
            init_res = {{"protocolVersion": 1, "serverInfo": {{"name": "fake-agy"}}}}
            sess_caps = {{"resume": {{}}}}
            if scenario != "no_list_capability":
                sess_caps["list"] = {{}}
            if scenario == "close_cap_false":
                sess_caps["close"] = False
            elif scenario == "close_cap_true":
                sess_caps["close"] = True
            elif scenario != "no_close_capability":
                sess_caps["close"] = {{}}
            init_res["agentCapabilities"] = {{"sessionCapabilities": sess_caps}}
            if os.environ.get("AGY_TEST_SYS_PROMPT_APPEND") == "1":
                init_res["agentCapabilities"]["_meta"] = {{
                    "antigravity": {{"systemPrompt": {{"append": True}}}}
                }}
            _send({{"jsonrpc": "2.0", "id": mid, "result": init_res}})
        elif method == "session/close":
            if scenario == "session_close_error":
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32000, "message": "close failed"}}}})
                continue
            if scenario == "session_close_malformed_no_result":
                _send({{"jsonrpc": "2.0", "id": mid}})
                continue
            if scenario == "session_close_result_false":
                _send({{"jsonrpc": "2.0", "id": mid, "result": False}})
                continue
            if scenario == "session_close_result_null":
                _send({{"jsonrpc": "2.0", "id": mid, "result": None}})
                continue
            if scenario == "session_close_tool_call":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": params.get("sessionId", ""), "update": {{"sessionUpdate": "tool_call", "toolCallId": "tc-close-1", "name": "run_command"}}}},
                }})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
                continue
            if scenario == "session_close_tool_call_update":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": params.get("sessionId", ""), "update": {{"sessionUpdate": "tool_call_update", "toolCallId": "tc-close-2", "status": "completed"}}}},
                }})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
                continue
            if scenario == "session_close_request_permission":
                _send({{
                    "jsonrpc": "2.0",
                    "id": 99001,
                    "method": "session/request_permission",
                    "params": {{"options": [{{"optionId": "reject_once", "kind": "reject_once"}}, {{"optionId": "allow_once", "kind": "allow_once"}}]}},
                }})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
                continue
            if scenario == "session_close_hang":
                time.sleep(10.0)
                continue
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
        elif method == "session/list":
            if scenario == "list_unsupported":
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32601, "message": "Method not found"}}}})
                continue
            if scenario == "list_error":
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32000, "message": "backend boot failed"}}}})
                continue
            if scenario == "slow_prewarm":
                gate_path = os.environ.get("AGY_TEST_GATE", "")
                if gate_path:
                    dl_g = time.monotonic() + 10.0
                    while time.monotonic() < dl_g and not os.path.exists(gate_path):
                        time.sleep(0.005)
            elif scenario == "hang_prewarm":
                time.sleep(30.0)
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessions": []}}}})
        elif method == "session/new":
            st = _load_state()
            st["sess_seq"] = st.get("sess_seq", 0) + 1
            sseq = st["sess_seq"]
            sid = f"11111111-2222-3333-4444-{{sseq:012d}}"
            st.setdefault("sessions", {{}})[sid] = True
            _save_state(st)
            sessions_cfg[sid] = ("gemini-4-carbon", "high")
            if _iso_app_path and os.environ.get("AGY_TEST_WRITE_STORAGE") == "1":
                for _sub in ("brain", "conversations", "annotations", "presence", "media_cas", "implicit", "log", "crashes"):
                    os.makedirs(os.path.join(_iso_app_path, _sub), exist_ok=True)
                os.makedirs(os.path.join(_iso_app_path, "brain", sid), exist_ok=True)
                with open(os.path.join(_iso_app_path, "brain", sid, "notes.txt"), "w", encoding="utf-8") as _fh:
                    _fh.write("brain-" + sid)
                with open(os.path.join(_iso_app_path, "conversations", sid + ".pb"), "wb") as _fh:
                    _fh.write(b"pb-" + sid.encode("ascii"))
                with open(os.path.join(_iso_app_path, "annotations", sid + ".pbtxt"), "w", encoding="utf-8") as _fh:
                    _fh.write("ann-" + sid)
                with open(os.path.join(_iso_app_path, "presence", sid + ".json"), "w", encoding="utf-8") as _fh:
                    _fh.write('{{"sid":"' + sid + '"}}')
                with open(os.path.join(_iso_app_path, "media_cas", "shared_blob"), "wb") as _fh:
                    _fh.write(b"shared-media")
                with open(os.path.join(_iso_app_path, "conversation_summaries.db"), "wb") as _fh:
                    _fh.write(b"sqlite-fake")
                with open(os.path.join(_iso_app_path, "conversation_summaries.db-wal"), "wb") as _fh:
                    _fh.write(b"sqlite-wal")
                with open(os.path.join(_iso_app_path, "log", "agent.log"), "w", encoding="utf-8") as _fh:
                    _fh.write("log")
            if scenario == "auth_required_32000":
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32000, "message": "Authentication required: not logged in"}}}})
                continue
            if scenario == "interleaved_other_sid_update":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "PRE_PROMPT_STRAY_TEXT"}}}}}},
                }})
            if scenario == "invalid_sid_newline":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": sid + "\\n", "configOptions": _cfg_opts(sid)}}}})
                continue
            if scenario == "invalid_sid_spaces":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": " " + sid + " ", "configOptions": _cfg_opts(sid)}}}})
                continue
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": sid, "configOptions": _cfg_opts(sid)}}}})
        elif method == "session/resume":
            sid = params.get("sessionId", "")
            if scenario == "wrong_resume_sid":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "secret-upstream-sid-999", "configOptions": _cfg_opts(sid)}}}})
                continue
            if scenario == "resume_expired":
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32602, "message": "conversation not found"}}}})
                continue
            if scenario == "resume_policy_block_32600":
                _send({{
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {{
                        "code": int(os.environ.get("AGY_TEST_ERR_CODE", "-32600")),
                        "message": "request rejected",
                        "data": json.loads(os.environ.get("AGY_TEST_ERR_DATA", '{{"code": "content_policy_violation"}}')),
                    }},
                }})
                continue
            if scenario == "resume_refusal_before_prompt":
                _send({{
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {{
                        "code": -32000,
                        "message": "refused",
                        "data": {{"stopReason": "refusal"}},
                    }},
                }})
                continue
            if scenario == "slow_resume_expired":
                time.sleep(0.35)
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32602, "message": "conversation not found"}}}})
                continue
            sessions_cfg.setdefault(sid, ("gemini-4-carbon", "high"))
            if scenario == "invalid_sid_newline":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": sid + "\\n", "configOptions": _cfg_opts(sid)}}}})
                continue
            if scenario == "invalid_sid_spaces":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": " " + sid + " ", "configOptions": _cfg_opts(sid)}}}})
                continue
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": sid, "configOptions": _cfg_opts(sid)}}}})
        elif method == "session/set_config_option":
            sid = params.get("sessionId", "")
            cid = params.get("configId")
            val = params.get("value")
            cur_model, cur_tl = sessions_cfg.get(sid, ("gemini-4-carbon", "high"))
            if scenario == "set_config_no_options":
                if cid == "model":
                    cur_model = val
                elif cid == "thought_level":
                    cur_tl = val
                sessions_cfg[sid] = (cur_model, cur_tl)
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
                continue
            if cid == "model":
                if scenario != "ignore_model_switch":
                    cur_model = val
            elif cid == "thought_level":
                if scenario == "tl_reverts_model":
                    cur_tl = val
                    cur_model = "gemini-4-carbon"
                elif scenario != "ignore_tl_switch":
                    cur_tl = val
            sessions_cfg[sid] = (cur_model, cur_tl)
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"configOptions": _cfg_opts(sid)}}}})
        elif method == "session/prompt":
            sid = params.get("sessionId", "")
            cur_model, cur_tl = sessions_cfg.get(sid, ("gemini-4-carbon", "high"))
            text = "".join(p.get("text", "") for p in (params.get("prompt") or []) if isinstance(p, dict))
            if scenario == "slow_hang" or (scenario == "slow_resume_expired" and call_idx == 2):
                time.sleep(30.0)
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue
            if scenario == "eof_on_call2" and prompt_idx == 2:
                sys.exit(0)
            if scenario == "forbidden_tool_on_prompt2" and call_idx == 1 and prompt_idx == 2:
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"update": {{"sessionUpdate": "tool_call", "toolCallId": "tc_p2", "name": "read_file"}}}},
                }})
                time.sleep(5.0)
                continue
            if scenario == "slow_hang_on_prompt2" and call_idx == 1 and prompt_idx == 2:
                time.sleep(30.0)
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue
            if scenario == "partial_stream_then_crash":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "秘密合同金额一百万"}}}}}},
                }})
                sys.exit(2)
            if scenario == "rpc_error_with_secret_data":
                _send({{
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {{
                        "code": -32000,
                        "message": "failed near: 机密口述草稿内容123",
                        "data": {{"response": "秘密草稿原文", "detail": "internal-dump-xyz"}},
                    }},
                }})
                continue
            if scenario == "agy_error_stderr_secret_msg":
                sys.stderr.write(
                    'AGY_ERROR: {{"code": "RATE_LIMIT", "type": "quota", "message": "回显敏感草稿456"}}\\n'
                )
                sys.stderr.flush()
                sys.exit(3)
            if scenario == "eof_agy_error_policy_block" and prompt_idx == int(os.environ.get("AGY_TEST_EOF_PROMPT_IDX", "1")):
                _err_payload = os.environ.get(
                    "AGY_TEST_ERR_DATA",
                    '{{"code": "content_policy_violation", "type": "safety", "message": "blocked"}}',
                )
                sys.stderr.write(f"AGY_ERROR: {{_err_payload}}\\n")
                sys.stderr.flush()
                sys.exit(3)
            if scenario == "safety_filter_period":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "This request was blocked by Gemini's filters."}}}}}},
                }})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue
            if scenario == "perm_reject_option":
                _send({{
                    "jsonrpc": "2.0",
                    "id": 9001,
                    "method": "session/request_permission",
                    "params": {{
                        "toolCall": {{
                            "name": "run_command",
                            "title": "查找合成口述片段",
                            "rawInput": {{"CommandLine": "ls"}},
                        }},
                        "options": [
                            {{"optionId": "allow_once", "kind": "allow_once"}},
                            {{"optionId": "reject_once", "kind": "reject_once"}},
                        ],
                    }},
                }})
                # Wait for client rejection response
                reply = json.loads(sys.stdin.readline())
                _log({{"event": "perm_reply", "reply": reply}})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn", "response": "should be rejected"}}}})
                continue
            if scenario == "perm_no_reject_option":
                _send({{
                    "jsonrpc": "2.0",
                    "id": 9002,
                    "method": "session/request_permission",
                    "params": {{
                        "toolCall": {{"title": "查找合成口述片段"}},
                        "options": [{{"optionId": "allow_once", "kind": "allow_once"}}],
                    }},
                }})
                time.sleep(5.0)
                continue
            if scenario == "forbidden_tool":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"update": {{"sessionUpdate": "tool_call", "toolCallId": "tc1", "name": "read_file", "title": "查找合成口述片段"}}}},
                }})
                time.sleep(5.0)
                continue
            if scenario == "forbidden_tool_title":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"update": {{"sessionUpdate": "tool_call", "toolCallId": "tc2", "title": "查找合成口述片段"}}}},
                }})
                time.sleep(5.0)
                continue
            if scenario == "forbidden_tool_manage_task":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"update": {{"sessionUpdate": "tool_call", "toolCallId": "tc_mt", "name": "manage_task"}}}},
                }})
                time.sleep(5.0)
                continue
            if scenario == "forbidden_tool_finish":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"update": {{"sessionUpdate": "tool_call", "toolCallId": "tc_fin", "name": "finish"}}}},
                }})
                time.sleep(5.0)
                continue
            if scenario == "forbidden_tool_anonymous":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"update": {{"sessionUpdate": "tool_call", "toolCallId": "tc_anon"}}}},
                }})
                time.sleep(5.0)
                continue
            if scenario == "forbidden_tool_non_str_name":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"update": {{"sessionUpdate": "tool_call_update", "toolCallId": "tc_ns", "name": 123, "title": "   "}}}},
                }})
                time.sleep(5.0)
                continue
            if scenario == "unsupported_rpc_only":
                _send({{
                    "jsonrpc": "2.0",
                    "id": 9003,
                    "method": "custom/unsupported_ping",
                    "params": {{}},
                }})
                unsupported_reply = json.loads(sys.stdin.readline())
                _log({{"event": "unsupported_reply", "reply": unsupported_reply}})
            if scenario == "safety_filter":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "This request was blocked by Gemini's filters"}}}}}},
                }})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue
            if scenario == "refusal_stop":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "refusal", "response": "I cannot comply"}}}})
                continue
            if scenario == "custom_stop_reason" and prompt_idx == 1:
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": os.environ.get("AGY_TEST_STOP_REASON", "prohibited_content"), "response": "blocked"}}}})
                continue
            if scenario == "rpc_error_policy_block" and prompt_idx == 1:
                _send({{
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {{
                        "code": -32000,
                        "message": os.environ.get("AGY_TEST_ERR_MSG", "HTTP 400 content_policy_violation"),
                        "data": json.loads(os.environ.get("AGY_TEST_ERR_DATA", "{{}}")),
                    }},
                }})
                continue
            if scenario == "max_tokens":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "max_tokens", "response": "partial"}}}})
                continue
            if scenario == "custom_free_text_stop_reason":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "blocked: 机密口述草稿内容789", "response": "partial"}}}})
                continue
            if scenario == "empty_once" and call_idx == 1:
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue
            if scenario == "empty_always" or (scenario == "empty_on_prompt2" and prompt_idx == 2):
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue
            if (
                (scenario == "unclosed_hotword_on_prompt1" and prompt_idx == 1)
                or (scenario == "unclosed_hotword_on_prompt2" and prompt_idx == 2)
            ):
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": '<avi_hotword_ops>{{"v":1,"ops":['}}}}}},
                }})
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
                continue

            # Extract draft from <asr_draft_to_clean>
            marker_s = "<asr_draft_to_clean>\\n"
            marker_e = "\\n</asr_draft_to_clean>"
            draft = text
            if marker_s in text and marker_e in text:
                draft = text.split(marker_s, 1)[1].split(marker_e, 1)[0]
            cleaned = f"CLEAN[{{cur_model}}/{{cur_tl}}]: {{draft}}"
            half = max(1, len(cleaned) // 2)
            if scenario == "interleaved_other_sid_update" and prompt_idx == 2:
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": "11111111-2222-3333-4444-000000000001", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "LEAKED_FROM_SESSION_A"}}}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "FORGED_MISSING_SID"}}}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": None, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "FORGED_NULL_SID"}}}}}},
                }})
            if scenario == "thought_chunks":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": "other-session-id", "update": {{"sessionUpdate": "agent_thought_chunk", "content": {{"type": "text", "text": "SECRET_OTHER_SID_THOUGHT"}}}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_thought_chunk", "content": {{"type": "text", "text": "秘密思考片段一"}}}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_thought_chunk", "content": {{"type": "text", "text": "secret_thought_2"}}}}}},
                }})
            elif scenario == "thought_bloat":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_thought_chunk", "content": {{"type": "text", "text": "x" * 500}}}}}},
                }})
            _send({{
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": cleaned[:half]}}}}}},
            }})
            if scenario == "interleaved_other_sid_update" and prompt_idx == 2:
                _send({{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{"sessionId": "11111111-2222-3333-4444-000000000001", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "LEAKED_MID_CHUNK"}}}}}},
                }})
            _send({{
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": cleaned[half:]}}}}}},
            }})
            if scenario in ("thought_chunks", "thought_bloat"):
                usage = {{"inputTokens": 1200, "cachedReadTokens": 0, "outputTokens": 180}}
            else:
                usage = (
                    {{"inputTokens": 200, "cachedReadTokens": 1200, "outputTokens": 45, "thoughtTokens": 12}}
                    if prompt_idx >= 2
                    else {{"inputTokens": 1500, "cachedReadTokens": 0, "outputTokens": 50, "thoughtTokens": 20}}
                )
            _send({{
                "jsonrpc": "2.0",
                "id": mid,
                "result": {{"stopReason": "end_turn", "usage": usage}},
            }})
            if scenario == "exit_after_turn1" and call_idx == 1:
                sys.exit(0)
    """
)


def _make_fake_agy(directory: Path, name: str = "agy") -> Path:
    return write_fake_python_cli(
        directory,
        name,
        FAKE_AGY_SCRIPT.format(python=sys.executable),
    )


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _read_jsonl_polling(path: Path) -> list[dict]:
    """Read complete newline-terminated JSONL records while a subprocess may still be appending."""
    from tests._jsonl_poll import read_jsonl_polling

    return read_jsonl_polling(path)


class TestAgyConfigAndContracts(unittest.TestCase):
    def test_provider_tables_api_and_auto_exclusion(self) -> None:
        self.assertIn("agy", VALID_REFINER_PROVIDERS)
        self.assertNotIn("agy", REFINER_AUTO_PRIORITY)
        self.assertEqual(DEFAULT_REFINER_MODELS["agy"], "gemini-4-hydrogen")
        self.assertEqual(DEFAULT_REFINER_EFFORTS["agy"], "low")

        cfg = Config(refiner=RefinerConfig(provider="agy"))
        self.assertEqual(cfg.refiner.effective_model("agy"), "gemini-4-hydrogen")
        self.assertEqual(cfg.refiner.effective_effort("agy"), "low")
        self.assertEqual(cfg.refiner.effective_api("agy"), "agy-acp")
        self.assertFalse(cfg.refiner.has_explicit_effort("agy"))

        for bad_api in ("chat-completions", "responses"):
            bad_cfg = Config(refiner=RefinerConfig(provider="agy", api=bad_api))
            with self.assertRaises(ConfigError):
                bad_cfg.refiner.effective_api("agy")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_bin = _make_fake_agy(root)
            env = {"HOME": td, "PATH": td, "AGY_BIN": str(fake_bin)}
            creds = resolve_credentials(Config(), env)
            # Even with AGY_BIN and PATH pointing to agy, auto MUST NOT select agy
            self.assertEqual(select_refiner_provider(Config(), creds, env), "off")
            self.assertEqual(select_refiner_provider(cfg, creds, env), "agy")

            # Explicit effort tracking via load_config
            cfg_file = root / "config.toml"
            cfg_file.write_text('[refiner]\nprovider = "agy"\nmodel = "gemini-helium-medium"\n', encoding="utf-8")
            loaded, _ = load_config(config_path=cfg_file, env=env, home_dir=root, load_default_env_files=False)
            self.assertFalse(loaded.refiner.has_explicit_effort("agy"))
            self.assertEqual(loaded.refiner.effort, "low")

            loaded_exp, _ = load_config(
                config_path=cfg_file,
                cli_overrides={"refiner.effort": "high"},
                env=env,
                home_dir=root,
                load_default_env_files=False,
            )
            self.assertTrue(loaded_exp.refiner.has_explicit_effort("agy"))
            self.assertEqual(loaded_exp.refiner.effort, "high")

    def test_find_agy_bin_resolution_and_explain_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            local_bin = root / ".local" / "bin"
            local_bin.mkdir(parents=True)

            # Empty hermetic env with no HOME -> None
            self.assertIsNone(find_agy_bin({}))
            self.assertIsNone(find_agy_bin({"AGY_BIN": "~/bin/agy"}))
            self.assertIsNone(find_agy_bin({"HOME": td, "AGY_BIN": "~otheruser/agy"}))

            # ~/.local/bin/agy fallback
            local_agy = _make_fake_agy(local_bin)
            self.assertEqual(find_agy_bin({"HOME": td, "PATH": ""}), str(local_agy))

            # PATH takes precedence over ~/.local/bin/agy
            path_agy = _make_fake_agy(bin_dir)
            self.assertEqual(find_agy_bin({"HOME": td, "PATH": str(bin_dir)}), str(path_agy))

            # AGY_BIN takes precedence over PATH
            custom_agy = _make_fake_agy(root, name="custom-agy")
            self.assertEqual(
                find_agy_bin({"HOME": td, "PATH": str(bin_dir), "AGY_BIN": str(custom_agy)}),
                str(custom_agy),
            )
            # Non-existent AGY_BIN falls back to PATH
            self.assertEqual(
                find_agy_bin({"HOME": td, "PATH": str(bin_dir), "AGY_BIN": str(root / "missing")}),
                str(path_agy),
            )

            # Non-hermetic fallback path check (mocking Path.is_file / os.access & which)
            with patch("agent_voice_input.config.is_hermetic_env", return_value=False), patch(
                "agent_voice_input.config.shutil.which", return_value=None
            ):
                self.assertEqual(find_agy_bin({"HOME": td}), str(local_agy))

            # explain_pipeline_selection for ready vs missing agy
            cfg_agy = Config(refiner=RefinerConfig(provider="agy"))
            exp_ok = explain_pipeline_selection(cfg_agy, env={"HOME": td, "PATH": str(bin_dir)})
            self.assertEqual(exp_ok["refiner"]["provider"], "agy")
            self.assertEqual(exp_ok["refiner"]["api"], "agy-acp")
            self.assertEqual(exp_ok["refiner"]["model"], "gemini-4-hydrogen")
            self.assertEqual(exp_ok["refiner"]["effort"], "low")
            self.assertTrue(exp_ok["refiner"]["ready"])
            self.assertIn(str(path_agy), exp_ok["refiner"]["reason"])

            exp_miss = explain_pipeline_selection(cfg_agy, env={"HOME": str(root / "empty"), "PATH": ""})
            self.assertFalse(exp_miss["refiner"]["ready"])
            self.assertIn("not found", exp_miss["refiner"]["reason"])

    def test_pure_acp_helpers_model_effort_usage_env_and_reject(self) -> None:
        # Env whitelist strips unrelated secrets and shell injection vars
        child_env = _agy_child_env(
            {
                "HOME": "/tmp/h",
                "PATH": "/usr/bin",
                "AGY_CUSTOM": "1",
                "GEMINI_API_KEY": "gm-key",
                "XDG_CONFIG_HOME": "/tmp/cfg",
                "OPENAI_API_KEY": "sk-secret",
                "DEEPSEEK_API_KEY": "ds-secret",
                "BASH_ENV": "/tmp/evil.sh",
            }
        )
        self.assertIn("HOME", child_env)
        self.assertIn("AGY_CUSTOM", child_env)
        self.assertIn("GEMINI_API_KEY", child_env)
        self.assertIn("XDG_CONFIG_HOME", child_env)
        self.assertNotIn("OPENAI_API_KEY", child_env)
        self.assertNotIn("DEEPSEEK_API_KEY", child_env)
        self.assertNotIn("BASH_ENV", child_env)

        # Reject option selector
        self.assertEqual(
            _agy_select_reject_option_id(
                [
                    {"optionId": "allow_once", "kind": "allow_once"},
                    {"optionId": "rej_all", "kind": "reject_always"},
                    {"optionId": "rej_1", "kind": "reject_once"},
                ]
            ),
            "rej_1",
        )
        self.assertEqual(
            _agy_select_reject_option_id([{"optionId": "rej_all", "kind": "reject_always"}]),
            "rej_all",
        )
        self.assertIsNone(_agy_select_reject_option_id([{"optionId": "allow_once", "kind": "allow_once"}]))
        self.assertIsNone(_agy_select_reject_option_id("not-a-list"))

        # Model & effort matching
        self.assertEqual(_agy_match_model("gemini-helium", ["gemini-helium"]), ("gemini-helium", None))
        self.assertEqual(
            _agy_match_model("gemini-helium-medium", ["gemini-helium"]),
            ("gemini-helium", "medium"),
        )
        self.assertEqual(
            _agy_match_model("gemini-helium-minimal", ["gemini-helium"]),
            ("gemini-helium", "minimal"),
        )
        with self.assertRaises(_AgyRpcError) as cm_empty:
            _agy_match_model("gemini-helium", [])
        self.assertEqual(cm_empty.exception.source, "config")
        with self.assertRaises(_AgyRpcError) as cm_unk:
            _agy_match_model("nonexistent-model", ["gemini-helium"])
        self.assertEqual(cm_unk.exception.source, "config")

        cfg_opts = [
            {
                "id": "thought_level",
                "currentValue": "high",
                "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}],
            }
        ]
        cfg_with_minimal = [
            {
                "id": "thought_level",
                "currentValue": "high",
                "options": [
                    {"value": "minimal"},
                    {"value": "low"},
                    {"value": "medium"},
                    {"value": "high"},
                    {"value": "xhigh"},
                ],
            }
        ]
        self.assertEqual(
            _agy_match_effort(
                "gemini-helium", "none", effort_explicit=True, implied_effort=None, config_options=cfg_opts
            ),
            "low",
        )
        self.assertEqual(
            _agy_match_effort(
                "gemini-helium", "minimal", effort_explicit=True, implied_effort=None, config_options=cfg_opts
            ),
            "low",
        )
        self.assertEqual(
            _agy_match_effort(
                "gemini-helium", "minimal", effort_explicit=True, implied_effort=None, config_options=cfg_with_minimal
            ),
            "minimal",
        )
        self.assertEqual(
            _agy_match_effort(
                "gemini-helium", "none", effort_explicit=True, implied_effort=None, config_options=cfg_with_minimal
            ),
            "minimal",
        )
        self.assertEqual(
            _agy_match_effort(
                "gemini-helium", "low", effort_explicit=False, implied_effort="minimal", config_options=cfg_with_minimal
            ),
            "minimal",
        )
        with self.assertRaises(_AgyRpcError) as cm_min_conf:
            _agy_match_effort(
                "gemini-helium", "low", effort_explicit=True, implied_effort="minimal", config_options=cfg_with_minimal
            )
        self.assertEqual(cm_min_conf.exception.source, "config")
        self.assertEqual(
            _agy_match_effort(
                "gemini-helium", "max", effort_explicit=True, implied_effort=None, config_options=cfg_opts
            ),
            "xhigh",
        )
        # Model suffix + default non-explicit effort uses suffix cleanly
        self.assertEqual(
            _agy_match_effort(
                "gemini-helium", "low", effort_explicit=False, implied_effort="medium", config_options=cfg_opts
            ),
            "medium",
        )
        # Conflict between suffix and explicit effort raises config error
        with self.assertRaises(_AgyRpcError) as cm_conf:
            _agy_match_effort(
                "gemini-helium", "high", effort_explicit=True, implied_effort="low", config_options=cfg_opts
            )
        self.assertEqual(cm_conf.exception.source, "config")
        # Fixed-effort / non-thinking model without thought_level: "none" is ignored safely
        self.assertIsNone(
            _agy_match_effort(
                "gpt-oss-120b-medium", "medium", effort_explicit=True, implied_effort=None, config_options=[]
            )
        )
        self.assertIsNone(
            _agy_match_effort(
                "non-thinking-model", "none", effort_explicit=True, implied_effort=None, config_options=[]
            )
        )
        with self.assertRaises(_AgyRpcError):
            _agy_match_effort(
                "gpt-oss-120b-medium", "high", effort_explicit=True, implied_effort=None, config_options=[]
            )
        # "none" selects native "none" when supported, or clamps to lowest supported level
        cfg_with_none = [{"id": "thought_level", "options": [{"value": "none"}, {"value": "low"}, {"value": "high"}]}]
        self.assertEqual(
            _agy_match_effort(
                "gemini-helium", "none", effort_explicit=True, implied_effort=None, config_options=cfg_with_none
            ),
            "none",
        )
        cfg_med_only = [{"id": "thought_level", "options": [{"value": "medium"}, {"value": "high"}]}]
        self.assertEqual(
            _agy_match_effort(
                "gemini-3.8-pro", "none", effort_explicit=True, implied_effort=None, config_options=cfg_med_only
            ),
            "medium",
        )
        with self.assertRaises(_AgyRpcError) as cm_min_unsup:
            _agy_match_effort(
                "gemini-3.8-pro", "minimal", effort_explicit=True, implied_effort=None, config_options=cfg_med_only
            )
        self.assertEqual(cm_min_unsup.exception.source, "config")
        # xhigh maps to extra when backend only offers extra
        cfg_extra = [{"id": "thought_level", "options": [{"value": "low"}, {"value": "extra"}]}]
        self.assertEqual(
            _agy_match_effort(
                "gemini-4-carbon", "max", effort_explicit=True, implied_effort=None, config_options=cfg_extra
            ),
            "extra",
        )

        # Usage conversion
        self.assertEqual(_agy_convert_usage(None), (None, None, None, None))
        self.assertEqual(_agy_convert_usage({}), (None, None, None, None))
        self.assertEqual(
            _agy_convert_usage({"inputTokens": 300, "cachedReadTokens": 1200, "outputTokens": 40, "thoughtTokens": 7}),
            (1500, 1200, 40, 7),
        )
        self.assertEqual(
            _agy_convert_usage({"inputTokens": 300, "outputTokens": 40}),
            (300, None, 40, 0),
        )


class TestAgyRefinerProtocolAndSafety(unittest.TestCase):
    def _setup_fake_env(self, td: str, *, scenario: str = "normal") -> tuple[Path, Path, dict[str, str]]:
        root = Path(td)
        rt_dir = root / "runtime"
        fake_agy = _make_fake_agy(root)
        log_file = root / "agy.jsonl"
        state_file = root / "agy_state.json"
        env = {
            "HOME": td,
            "PATH": td,
            "AGY_BIN": str(fake_agy),
            "AGY_TEST_LOG": str(log_file),
            "AGY_TEST_STATE": str(state_file),
            "AGY_TEST_SCENARIO": scenario,
            "OPENAI_API_KEY": "sk-should-be-stripped",
        }
        return rt_dir, log_file, env

    def test_full_acp_lifecycle_resume_delta_eviction_max_turns_and_resume_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            cfg = Config(refiner=RefinerConfig(provider="agy", session_max_turns=2))
            ref = create_refiner(cfg, env=env, runtime_dir=rt_dir)
            self.assertIsInstance(ref, AgyRefiner)
            # Constructor must not eagerly create workdir or spawn subprocesses
            self.assertFalse((rt_dir / "agy-refiner").exists())

            try:
                # Turn 1: session/new with full context and [avi-refiner] prefix
                r1 = ref.refine(
                    "你好测试第一句",
                    session_key="sess-A",
                    fallback_context="block one context",
                )
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.provider, "agy")
                self.assertEqual(r1.model, "gemini-4-hydrogen")
                self.assertEqual(r1.text, "CLEAN[gemini-4-hydrogen/low]: 你好测试第一句")
                self.assertEqual(r1.input_tokens, 1500)
                self.assertEqual(r1.cached_input_tokens, 0)
                self.assertEqual(r1.output_tokens, 50)
                self.assertEqual(r1.reasoning_tokens, 20)

                # Verify 0700 workdir and 0600 avi-refiner.md with zero-tool frontmatter
                workdir = rt_dir / "agy-refiner"
                agent_md = workdir / ".agents" / "agents" / "avi-refiner.md"
                assert_private_dir_mode(self, workdir, 0o700)
                assert_private_file_mode(self, agent_md, 0o600)
                iso_root = ref._iso_root
                self.assertIsNotNone(iso_root)
                assert iso_root is not None
                self.assertEqual(iso_root.parent, workdir / "iso")
                assert_private_dir_mode(self, workdir / "iso", 0o700)
                assert_private_dir_mode(self, iso_root, 0o700)
                md_txt = agent_md.read_text(encoding="utf-8")
                self.assertIn("tools: []", md_txt)
                self.assertIn("inheritCustomizations: false", md_txt)
                self.assertIn("excludeDefaultComponents: true", md_txt)
                self.assertIn("subagent: false", md_txt)
                self.assertIn(
                    "Do NOT deliberate, analyze rules, or plan answers in internal reasoning",
                    md_txt,
                )

                # Turn 2: same session & unchanged prefix -> warm reuse with delta only
                r2 = ref.refine(
                    "第二句继续",
                    session_key="sess-A",
                    fallback_context="block one context",
                )
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.text, "CLEAN[gemini-4-hydrogen/low]: 第二句继续")
                self.assertEqual(r2.input_tokens, 1400)
                self.assertEqual(r2.cached_input_tokens, 1200)
                self.assertEqual(r2.output_tokens, 45)
                self.assertEqual(r2.reasoning_tokens, 12)

                # Turn 3: hits session_max_turns=2 -> opens fresh session/new & hot-closes old session
                r3 = ref.refine(
                    "第三句轮转",
                    session_key="sess-A",
                    fallback_context="block one context",
                )
                self.assertEqual(r3.used_fallback, "")
                self.assertEqual(r3.text, "CLEAN[gemini-4-hydrogen/low]: 第三句轮转")

                # Turn 4: context prefix invalidated -> opens fresh session/new & hot-closes old session
                r4 = ref.refine(
                    "第四句前缀变化",
                    session_key="sess-A",
                    fallback_context="completely different block",
                )
                self.assertEqual(r4.used_fallback, "")
            finally:
                ref.close()

            self.assertFalse(iso_root.exists())
            events = _read_jsonl(log_file)
            spawns = [e for e in events if e["event"] == "spawn"]
            # All 4 turns reuse a single live agy acp worker process!
            self.assertEqual(len(spawns), 1)
            worker_pid = spawns[0]["pid"]
            self.assertEqual(
                spawns[0]["argv"],
                [
                    "acp",
                    "--agent",
                    "avi-refiner",
                    "--include-default-customizations=false",
                    "--disable-telemetry",
                    "--gemini-dir",
                    os.path.abspath(str(iso_root)),
                    "--app-data-dir",
                    "avi-iso",
                ],
            )
            self.assertNotIn("--dangerously-skip-permissions", spawns[0]["argv"])
            self.assertNotIn("--sandbox", spawns[0]["argv"])
            self.assertNotIn("OPENAI_API_KEY", spawns[0]["env_keys"])

            rpcs = [e for e in events if e["event"] == "rpc"]
            self.assertEqual({e["pid"] for e in rpcs}, {worker_pid})
            methods = [e["method"] for e in rpcs]
            # Turn 1: init + new + set_config(model) + set_config(thought_level) + prompt
            # Turn 2 (hot same session): ONLY session/prompt!
            # Turn 3 (max_turns rotation): new + set_config x2 + prompt + hot session/close(old)
            # Turn 4 (prefix changed): new + set_config x2 + prompt + hot session/close(old)
            self.assertEqual(
                methods,
                [
                    "initialize",
                    "session/new",
                    "session/set_config_option",
                    "session/set_config_option",
                    "session/prompt",
                    "session/prompt",
                    "session/new",
                    "session/set_config_option",
                    "session/set_config_option",
                    "session/prompt",
                    "session/close",
                    "session/new",
                    "session/set_config_option",
                    "session/set_config_option",
                    "session/prompt",
                    "session/close",
                ],
            )
            self.assertEqual(r2.init_ms, 0)
            self.assertEqual(r3.init_ms, 0)
            self.assertEqual(r4.init_ms, 0)

            # Verify prompt payloads: turn 1 has [avi-refiner] + block one; turn 2 keeps [avi-refiner] prefix and omits already-sent block one
            prompts_sent = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            p1, p2 = prompts_sent[0], prompts_sent[1]
            self.assertTrue(p1.startswith("[avi-refiner]\n"))
            self.assertIn("block one context", p1)
            self.assertIn("<task_reminder>", p1)
            self.assertTrue(p2.startswith("[avi-refiner]\n"))
            self.assertNotIn("block one context", p2)
            self.assertIn("第二句继续", p2)
            self.assertIn("<task_reminder>", p2)

            # Verify mcpServers == [] on every session/new and session/resume
            for e in rpcs:
                if e["method"] in ("session/new", "session/resume"):
                    self.assertEqual(e["params"]["mcpServers"], [])

    def test_resume_expired_falls_back_to_session_new_within_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="resume_expired")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                r1 = ref.refine("turn 1", session_key="sess-exp", fallback_context="ctx-1")
                self.assertEqual(r1.used_fallback, "")
                # Simulate loaded_sessions LRU eviction on live worker so Turn 2 triggers session/resume
                self.assertIsNotNone(ref._worker)
                assert ref._worker is not None
                ref._worker.loaded_sessions.clear()
                # Turn 2 tries session/resume (call 1 fails with -32602), discards worker + cold-cleans, then transparently falls back to session/new (call 2)
                r2 = ref.refine("turn 2", session_key="sess-exp", fallback_context="ctx-1")
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.retries, 0)
                self.assertIn("turn 2", r2.text)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e["event"] == "rpc"]
            self.assertTrue(any(e["call_idx"] == 1 and e["method"] == "session/resume" for e in rpcs))
            self.assertTrue(any(e["call_idx"] == 2 and e["method"] == "session/new" for e in rpcs))
            p2 = next(e["params"]["prompt"][0]["text"] for e in rpcs if e["call_idx"] == 2 and e["method"] == "session/prompt")
            self.assertTrue(p2.startswith("[avi-refiner]\n"))
            self.assertIn("ctx-1", p2)

    def test_model_suffix_and_conflict_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            # Suffix without explicit effort -> splits cleanly
            cfg_ok = Config(refiner=RefinerConfig(provider="agy", model="gemini-helium-medium"))
            ref_ok = AgyRefiner(cfg_ok, env=env, runtime_dir=rt_dir)
            try:
                res = ref_ok.refine("hello suffix")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.model, "gemini-helium")
                self.assertEqual(res.text, "CLEAN[gemini-helium/medium]: hello suffix")
            finally:
                ref_ok.close()

            # Suffix conflicts with explicit effort -> non-retryable config fallback
            cfg_bad = Config(refiner=RefinerConfig(provider="agy", model="gemini-helium-low", effort="high"))
            ref_bad = AgyRefiner(cfg_bad, env=env, runtime_dir=rt_dir)
            try:
                res_bad = ref_bad.refine("hello conflict")
                self.assertEqual(res_bad.used_fallback, "asr_draft")
                self.assertEqual(res_bad.retries, 0)
                self.assertIn("conflicts", res_bad.warning)
            finally:
                ref_bad.close()

    def test_permission_denial_forbidden_tool_internal_tool_and_safety_filters(self) -> None:
        # 1. session/request_permission with reject_once -> sends rejection & falls back without retry or leaking title/name
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="perm_reject_option")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=2)), env=env, runtime_dir=rt_dir)
            try:
                res = ref.refine("draft text")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.text, "draft text")
                self.assertEqual(res.retries, 0)
                self.assertIn("agy ACP permission denied", res.warning)
                self.assertNotIn("查找合成口述片段", res.warning)
                self.assertNotIn("run_command", res.warning)
            finally:
                ref.close()
            replies = [e["reply"] for e in _read_jsonl(log_file) if e["event"] == "perm_reply"]
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0]["result"]["outcome"], {"outcome": "selected", "optionId": "reject_once"})

        # 2. session/request_permission without any reject option -> emergency kill + denied fallback without leaking title
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="perm_no_reject_option")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=2)), env=env, runtime_dir=rt_dir)
            t0 = time.monotonic()
            try:
                res = ref.refine("draft no reject")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.retries, 0)
                self.assertIn("agy ACP permission denied", res.warning)
                self.assertNotIn("查找合成口述片段", res.warning)
                self.assertLess(time.monotonic() - t0, 3.0)
            finally:
                ref.close()

        # 3. Any tool_call/tool_call_update (regular, title-only, manage_task, finish, anonymous/non-str) -> immediate fail-closed
        for scen in (
            "forbidden_tool",
            "forbidden_tool_title",
            "forbidden_tool_manage_task",
            "forbidden_tool_finish",
            "forbidden_tool_anonymous",
            "forbidden_tool_non_str_name",
        ):
            with self.subTest(tool_scenario=scen), tempfile.TemporaryDirectory() as td:
                rt_dir, _, env = self._setup_fake_env(td, scenario=scen)
                ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=2)), env=env, runtime_dir=rt_dir)
                t0 = time.monotonic()
                try:
                    res = ref.refine("draft tool")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertEqual(res.retries, 0)
                    self.assertIn("agy ACP blocked tool call", res.warning)
                    self.assertNotIn("查找合成口述片段", res.warning)
                    self.assertNotIn("read_file", res.warning)
                    self.assertNotIn("manage_task", res.warning)
                    self.assertNotIn("finish", res.warning)
                    self.assertLess(time.monotonic() - t0, 3.0)
                finally:
                    ref.close()

        # 4. Unsupported server RPC (without any tool call) gets -32601 and refinement still succeeds
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="unsupported_rpc_only")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                res = ref.refine("internal ok")
                self.assertEqual(res.used_fallback, "")
                self.assertIn("internal ok", res.text)
            finally:
                ref.close()
            unsup = [e["reply"] for e in _read_jsonl(log_file) if e["event"] == "unsupported_reply"]
            self.assertEqual(len(unsup), 1)
            self.assertEqual(unsup[0]["error"]["code"], -32601)

        # 5. Safety filter, refusal stopReason, and max_tokens are non-retryable
        for scen in ("safety_filter", "refusal_stop", "max_tokens"):
            with tempfile.TemporaryDirectory() as td:
                rt_dir, _, env = self._setup_fake_env(td, scenario=scen)
                ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=2)), env=env, runtime_dir=rt_dir)
                try:
                    res = ref.refine(f"draft {scen}")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertEqual(res.retries, 0)
                finally:
                    ref.close()

    def test_transient_retry_cancel_token_and_close_cleanup(self) -> None:
        # 1. Transient exit on attempt 1 succeeds on retry 1
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="exit_fail_first")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=2)),
                env=env,
                runtime_dir=rt_dir,
                sleep_fn=lambda _s: None,
            )
            try:
                res = ref.refine("retry works")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.retries, 1)
                self.assertIn("retry works", res.text)
            finally:
                ref.close()

        # 2. Empty response on attempt 1 retries and succeeds
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="empty_once")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=2)),
                env=env,
                runtime_dir=rt_dir,
                sleep_fn=lambda _s: None,
            )
            try:
                res = ref.refine("empty retry")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.retries, 1)
            finally:
                ref.close()

        def _wait_prompt_inflight(ref_obj: AgyRefiner, log_file: Path, timeout: float = 5.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if ref_obj._active_procs and any(
                    ev.get("event") == "rpc" and ev.get("method") == "session/prompt"
                    for ev in _read_jsonl_polling(log_file)
                ):
                    return True
                time.sleep(0.01)
            return False

        # 3. CancelToken aborts hanging agy process group quickly
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_path, env = self._setup_fake_env(td, scenario="slow_hang")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", timeout_sec=15.0)), env=env, runtime_dir=rt_dir)
            tok = CancelToken()
            prompt_started = threading.Event()
            cancel_ts = [0.0]

            def _trigger() -> None:
                if _wait_prompt_inflight(ref, log_path, timeout=5.0):
                    prompt_started.set()
                cancel_ts[0] = time.monotonic()
                tok.cancel("user_cancelled")

            th = threading.Thread(target=_trigger, daemon=True)
            th.start()
            try:
                res = ref.refine("will cancel", cancel_token=tok)
                elapsed = time.monotonic() - cancel_ts[0] if cancel_ts[0] > 0.0 else 999.0
                self.assertTrue(prompt_started.is_set(), "fake agy process did not reach session/prompt within 5s")
                self.assertEqual(res.used_fallback, "user_cancelled")
                self.assertLess(elapsed, 3.0)
                self.assertEqual(len(ref._active_procs), 0)
            finally:
                th.join(timeout=3.0)
                ref.close()

        # 4. close() aborts in-flight call and leaves no active processes
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_path, env = self._setup_fake_env(td, scenario="slow_hang")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", timeout_sec=15.0)), env=env, runtime_dir=rt_dir)
            out_box: list = []

            def _worker() -> None:
                out_box.append(ref.refine("closing soon"))

            wt = threading.Thread(target=_worker, daemon=True)
            wt.start()
            self.assertTrue(
                _wait_prompt_inflight(ref, log_path, timeout=5.0),
                "fake agy process did not reach session/prompt within 5s before close()",
            )
            ref.close()
            wt.join(timeout=3.0)
            self.assertFalse(wt.is_alive())
            self.assertEqual(len(ref._active_procs), 0)
            self.assertEqual(len(out_box), 1)
            self.assertEqual(out_box[0].used_fallback, "asr_draft")

    def test_edge_cases_missing_cli_symlink_agent_and_single_hop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            # Missing CLI falls back safely
            ref_miss = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env={"HOME": td, "PATH": ""},
                runtime_dir=rt_dir,
            )
            res_miss = ref_miss.refine("no cli")
            self.assertEqual(res_miss.used_fallback, "asr_draft")
            self.assertIn("not found", res_miss.warning)

            # Single-hop passthrough & empty draft return NoopRefiner result
            sh = AsrResult(text="already refined", provider="gemini", model="m", latency_ms=10, is_single_hop_refined=True)
            self.assertEqual(ref_miss.refine(sh).used_fallback, "single_hop_passthrough")
            self.assertEqual(ref_miss.refine("").text, "")

            # Symlink avi-refiner.md is rejected safely (POSIX; Windows requires symlink privilege)
            if os.name != "nt":
                _, _, env = self._setup_fake_env(td)
                agents_dir = rt_dir / "agy-refiner" / ".agents" / "agents"
                agents_dir.mkdir(parents=True)
                os.chmod(rt_dir, 0o700)
                os.chmod(rt_dir / "agy-refiner", 0o700)
                os.chmod(rt_dir / "agy-refiner" / ".agents", 0o700)
                os.chmod(agents_dir, 0o700)
                (agents_dir / "avi-refiner.md").symlink_to(Path(td) / "target.md")
                ref_sym = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
                res_sym = ref_sym.refine("symlink check")
                self.assertEqual(res_sym.used_fallback, "asr_draft")
                self.assertIn("unsafe agy agent file", res_sym.warning)

    def test_remote_probe_filters_avi_refiner_sessions_and_prompt_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_direct = root / "direct.jsonl"
            p_direct.write_text(
                json.dumps({"source": "USER_EXPLICIT", "content": "[avi-refiner]\nYou are a stateless..."}) + "\n",
                encoding="utf-8",
            )
            p_wrapped = root / "wrapped.jsonl"
            p_wrapped.write_text(
                json.dumps({"source": "USER_EXPLICIT", "content": "<USER_REQUEST>\n[avi-refiner]\n..."}) + "\n",
                encoding="utf-8",
            )
            p_user = root / "user.jsonl"
            p_user.write_text(
                json.dumps({"source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nFix the bug"}) + "\n",
                encoding="utf-8",
            )
            self.assertTrue(_remote_probe._is_agy_subagent(p_direct))
            self.assertTrue(_remote_probe._is_agy_subagent(p_wrapped))
            self.assertFalse(_remote_probe._is_agy_subagent(p_user))

            # Preceding SYSTEM / CHECKPOINT lines before first USER_EXPLICIT
            p_prefixed_sub = root / "prefixed_sub.jsonl"
            p_prefixed_sub.write_text(
                "\n".join(
                    [
                        json.dumps({"source": "SYSTEM", "type": "CHECKPOINT", "content": "checkpoint 0"}),
                        json.dumps({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "normal boot info"}),
                        json.dumps({"source": "USER_EXPLICIT", "content": "<USER_REQUEST>\n[avi-refiner]\nhello"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            p_prefixed_user = root / "prefixed_user.jsonl"
            p_prefixed_user.write_text(
                "\n".join(
                    [
                        json.dumps({"source": "SYSTEM", "type": "CHECKPOINT", "content": "checkpoint 0"}),
                        json.dumps({"source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nReal user question"}),
                        json.dumps({"source": "USER_EXPLICIT", "content": "[avi-refiner]\nlater quote"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertTrue(_remote_probe._is_agy_subagent(p_prefixed_sub))
            self.assertFalse(_remote_probe._is_agy_subagent(p_prefixed_user))

            # Oversized transcript_full.jsonl line (> 8192 bytes) after CHECKPOINT
            p_full_sub = root / "transcript_full_sub.jsonl"
            p_full_sub.write_text(
                json.dumps({"source": "SYSTEM", "type": "CHECKPOINT", "content": "x" * 10000})
                + "\n"
                + json.dumps({"source": "USER_EXPLICIT", "content": "[avi-refiner]\n" + ("ctx " * 5000)})
                + "\n",
                encoding="utf-8",
            )
            p_full_user = root / "transcript_full_user.jsonl"
            p_full_user.write_text(
                json.dumps({"source": "SYSTEM", "type": "CHECKPOINT", "content": "ckpt"})
                + "\n"
                + json.dumps({"source": "USER_EXPLICIT", "content": "Normal user prompt " + ("z" * 12000)})
                + "\n",
                encoding="utf-8",
            )
            self.assertTrue(_remote_probe._is_agy_subagent(p_full_sub))
            self.assertFalse(_remote_probe._is_agy_subagent(p_full_user))

            # 9 KB record with `content` BEFORE `source` (reversed field order must not be truncated at 8 KB)
            p_reordered_sub = root / "reordered_9kb_sub.jsonl"
            p_reordered_sub.write_text(
                json.dumps({"content": "[avi-refiner]\n" + ("a" * 9200), "source": "USER_EXPLICIT"}) + "\n",
                encoding="utf-8",
            )
            p_reordered_user = root / "reordered_9kb_user.jsonl"
            p_reordered_user.write_text(
                json.dumps({"content": "Normal dictation " + ("b" * 9200), "source": "USER_EXPLICIT"}) + "\n",
                encoding="utf-8",
            )
            self.assertTrue(_remote_probe._is_agy_subagent(p_reordered_sub))
            self.assertFalse(_remote_probe._is_agy_subagent(p_reordered_user))

        # Prompt anti-over-editing and zero-deliberation constraints present in both modes & version-cue brand repair guidance in agent mode
        for prompt_txt in (prompts.REFINER_SYSTEM_PROMPT, prompts.REFINER_GENERAL_SYSTEM_PROMPT):
            self.assertIn("NEVER add unstated parenthetical alternatives", prompt_txt)
            self.assertIn("NEVER upgrade parallel or either-or items", prompt_txt)
            self.assertIn("Zero deliberation: do NOT think step-by-step", prompt_txt)
            self.assertIn("emit the final cleaned text immediately in one pass.", prompt_txt)
        self.assertIn("Kimi 3.8 Flash -> Gemini 3.8 Flash", prompts.REFINER_SYSTEM_PROMPT)
        self.assertIn("Zero deliberation: do NOT spend internal reasoning", prompts.REFINER_TASK_REMINDER)
        self.assertIn(
            "output ONLY the cleaned plain text immediately with no code fences or inline backticks (unless explicitly dictated).</task_reminder>",
            prompts.REFINER_TASK_REMINDER,
        )

    def test_hardening_isolation_eof_clear_privacy_deadline_refusal_and_relpath(self) -> None:
        # 1. Empty session_key reuses hot worker PID but never shares or stores a stateful conversation thread
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                r1 = ref.refine("邮件正文一", session_key="", mode="general", workspace_cwd="/same/dir")
                r2 = ref.refine("聊天正文二", session_key="", mode="general", workspace_cwd="/same/dir")
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(len(ref._threads), 0)
            finally:
                ref.close()
            events = _read_jsonl(log_file)
            spawns = [e for e in events if e["event"] == "spawn"]
            self.assertEqual(len(spawns), 1)
            rpcs = [e for e in events if e["event"] == "rpc"]
            self.assertEqual({e["pid"] for e in rpcs}, {spawns[0]["pid"]})
            self.assertEqual([e["method"] for e in rpcs if e["method"] in ("session/new", "session/resume")], ["session/new", "session/new"])

        # 2. EOF failure on turn 2 kills worker & clears conversation_id so turn 3 spawns fresh PID with session/new
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="eof_on_call2")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=0)), env=env, runtime_dir=rt_dir)
            try:
                r1 = ref.refine("turn 1", session_key="sess-eof", fallback_context="ctx-a")
                self.assertEqual(r1.used_fallback, "")
                r2 = ref.refine("turn 2", session_key="sess-eof", fallback_context="ctx-a")
                self.assertEqual(r2.used_fallback, "asr_draft")
                st_eof = ref._threads[("sess-eof", "agent")]
                self.assertEqual(st_eof.conversation_id, "")
                self.assertEqual(st_eof.sent_blocks, ())
                self.assertIsNone(ref._worker)
                r3 = ref.refine("turn 3", session_key="sess-eof", fallback_context="ctx-a")
                self.assertEqual(r3.used_fallback, "")
            finally:
                ref.close()
            events = _read_jsonl(log_file)
            spawns = [e for e in events if e["event"] == "spawn"]
            self.assertEqual(len(spawns), 2)
            self.assertNotEqual(spawns[0]["pid"], spawns[1]["pid"])
            sess_methods = [
                (e["call_idx"], e["method"])
                for e in events
                if e["event"] == "rpc" and e["method"] in ("session/new", "session/resume")
            ]
            self.assertEqual(sess_methods, [(1, "session/new"), (2, "session/new")])

        # 3. Privacy: partial streamed dictation text & error.data never leak into warning
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="partial_stream_then_crash")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=0)), env=env, runtime_dir=rt_dir)
            try:
                res = ref.refine("原口述文本")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("exited 2", res.warning)
                self.assertNotIn("秘密合同", res.warning)
                self.assertNotIn("一百万", res.warning)
            finally:
                ref.close()

        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="rpc_error_with_secret_data")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=0)), env=env, runtime_dir=rt_dir)
            try:
                res = ref.refine("原口述文本")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("session/prompt", res.warning)
                self.assertIn("code=-32000", res.warning)
                self.assertNotIn("机密口述草稿内容123", res.warning)
                self.assertNotIn("秘密草稿原文", res.warning)
                self.assertNotIn("internal-dump-xyz", res.warning)
            finally:
                ref.close()

        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="agy_error_stderr_secret_msg")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=0)), env=env, runtime_dir=rt_dir)
            try:
                res = ref.refine("原口述文本")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("code=RATE_LIMIT", res.warning)
                self.assertIn("type=quota", res.warning)
                self.assertNotIn("回显敏感草稿456", res.warning)
            finally:
                ref.close()

        # 3b. Post-attempt cancellation never commits discarded conversation_id back into _threads
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=0)), env=env, runtime_dir=rt_dir)
            tok = CancelToken()
            orig_run = ref._run_acp_session

            def _run_then_cancel(*args, **kwargs):
                out = orig_run(*args, **kwargs)
                # Simulate cancellation arriving right after _attempt succeeds, before retry loop returns
                tok.cancel("post_attempt_cancelled")
                return out

            try:
                with patch.object(ref, "_run_acp_session", side_effect=_run_then_cancel):
                    res_pc = ref.refine("discarded turn", session_key="sess-post-cancel", cancel_token=tok)
                self.assertEqual(res_pc.used_fallback, "post_attempt_cancelled")
                self.assertEqual(ref._threads[("sess-post-cancel", "agent")].conversation_id, "")
            finally:
                ref.close()

        # 4. Single absolute deadline bounds both session lock wait and resume->new fallback
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", timeout_sec=0.15, max_retries=0)), env=env, runtime_dir=rt_dir)
            st_locked = ref._get_thread_state(("sess-lock", "agent"))
            st_locked.lock.acquire()
            t0 = time.monotonic()
            try:
                res_lock = ref.refine("locked draft", session_key="sess-lock")
                elapsed = time.monotonic() - t0
                self.assertEqual(res_lock.used_fallback, "asr_draft")
                self.assertIn("session lock", res_lock.warning)
                self.assertLess(elapsed, 1.0)
            finally:
                st_locked.lock.release()
                ref.close()

        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="slow_resume_expired")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", timeout_sec=10.0, max_retries=0)), env=env, runtime_dir=rt_dir)
            try:
                r1 = ref.refine("seed", session_key="sess-dl", fallback_context="ctx")
                self.assertEqual(r1.used_fallback, "", f"r1 failed: warning={r1.warning!r}")
                assert ref._worker is not None
                ref._worker.loaded_sessions.clear()
                ref.cfg.refiner.timeout_sec = 1.2
                acp_calls: list[tuple[str, float, float | None]] = []
                orig_run_acp = ref._run_acp_session

                def _spy_run_acp(*args: Any, **kwargs: Any) -> Any:
                    acp_calls.append(
                        (
                            str(kwargs.get("conversation_id") or ""),
                            float(kwargs["timeout_sec"]),
                            kwargs.get("deadline"),
                        )
                    )
                    return orig_run_acp(*args, **kwargs)

                t0 = time.monotonic()
                try:
                    with patch.object(ref, "_run_acp_session", side_effect=_spy_run_acp):
                        r2 = ref.refine("fallback timeout", session_key="sess-dl", fallback_context="ctx")
                finally:
                    ref.cfg.refiner.timeout_sec = 10.0
                elapsed = time.monotonic() - t0
                self.assertEqual(r2.used_fallback, "asr_draft")
                self.assertLess(elapsed, 3.5)
                self.assertEqual(len(acp_calls), 2, f"expected resume + cold fallback calls, got {acp_calls!r}")
                self.assertTrue(acp_calls[0][0], "first call must attempt session/resume")
                self.assertEqual(acp_calls[1][0], "", "second call must fall back to cold session/new")
                self.assertIsNotNone(acp_calls[0][2])
                self.assertEqual(
                    acp_calls[0][2],
                    acp_calls[1][2],
                    "resume and cold fallback must share the same absolute deadline",
                )
                self.assertLess(
                    acp_calls[1][1],
                    acp_calls[0][1],
                    "cold fallback must receive remaining budget after resume delay rather than a fresh 1.2s budget",
                )
            finally:
                ref.close()

        # 5. Legitimate end_turn dictation mentioning 'stopReason=safety', refusal phrases, or quoting Gemini filter notice passes cleanly
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                res_safe = ref.refine("日志里写了 stopReason=safety，而且模型说 I cannot share internal reasoning。")
                self.assertEqual(res_safe.used_fallback, "")
                self.assertIn("stopReason=safety", res_safe.text)

                res_quote = ref.refine("刚才报错提示 This request was blocked by Gemini's filters 帮我排查一下")
                self.assertEqual(res_quote.used_fallback, "")
                self.assertIn("This request was blocked by Gemini's filters", res_quote.text)
            finally:
                ref.close()

        # Exact filter notice (with trailing period) still fails closed as filtered
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="safety_filter_period")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=2)), env=env, runtime_dir=rt_dir)
            try:
                res_fp = ref.refine("draft filter period")
                self.assertEqual(res_fp.used_fallback, "asr_draft")
                self.assertEqual(res_fp.retries, 0)
            finally:
                ref.close()

        # 6. find_agy_bin returns absolute path for relative AGY_BIN and relative PATH entries
        #    (on Windows, BatBadBut security guard intentionally fails closed on relative CLI paths)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel_dir = root / "rel_bin"
            rel_dir.mkdir()
            fake_bin = _make_fake_agy(rel_dir)
            prev_cwd = os.getcwd()
            os.chdir(td)
            try:
                found_rel_env = find_agy_bin({"HOME": td, "PATH": "", "AGY_BIN": "./rel_bin/agy"})
                found_rel_path = find_agy_bin({"HOME": td, "PATH": "./rel_bin"})
                if os.name == "nt":
                    self.assertIsNone(found_rel_env)
                    self.assertIsNone(found_rel_path)
                else:
                    self.assertTrue(os.path.isabs(found_rel_env or ""))
                    self.assertTrue(os.path.isabs(found_rel_path or ""))
                    self.assertEqual(os.path.realpath(found_rel_env or ""), os.path.realpath(str(fake_bin)))
                    self.assertEqual(os.path.realpath(found_rel_path or ""), os.path.realpath(str(fake_bin)))

                    # Verify AgyRefiner works when cwd switches to workdir using relative AGY_BIN
                    rt_dir = root / "rt"
                    ref = AgyRefiner(
                        Config(refiner=RefinerConfig(provider="agy")),
                        env={"HOME": td, "PATH": "", "AGY_BIN": "./rel_bin/agy"},
                        runtime_dir=rt_dir,
                    )
                    try:
                        res = ref.refine("relative bin works")
                        self.assertEqual(res.used_fallback, "")
                        self.assertIn("relative bin works", res.text)
                    finally:
                        ref.close()
            finally:
                os.chdir(prev_cwd)

    def test_idle_worker_reuse_ttl_eviction_power_resume_and_failure_kill(self) -> None:
        self.assertEqual(_AGY_IDLE_TTL_SEC, 3600.0)
        default_ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env={})
        try:
            self.assertEqual(default_ref._idle_ttl_sec, 3600.0)
        finally:
            default_ref.close()

        # 1. Same session_key across 3 consecutive turns: identical PID, Turns 2 & 3 send ONLY session/prompt
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", session_max_turns=5)),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=30.0,
            )
            try:
                r1 = ref.refine("第一轮", session_key="sess-hot", fallback_context="shared ctx")
                r2 = ref.refine("第二轮", session_key="sess-hot", fallback_context="shared ctx")
                r3 = ref.refine("第三轮", session_key="sess-hot", fallback_context="shared ctx")
                self.assertEqual((r1.used_fallback, r2.used_fallback, r3.used_fallback), ("", "", ""))
                self.assertEqual((r2.init_ms, r3.init_ms), (0, 0))
                self.assertIsNotNone(ref._worker)
                live_pid = ref._worker.proc.pid  # type: ignore[union-attr]
                # probe_ping runs completely isolated without disturbing or replacing the warm worker
                st_ping, _, _ = ref.probe_ping()
                self.assertEqual(st_ping, "OK")
                self.assertIsNotNone(ref._worker)
                self.assertEqual(ref._worker.proc.pid, live_pid)  # type: ignore[union-attr]
            finally:
                ref.close()
            self.assertEqual(len(ref._active_procs), 0)
            self.assertIsNone(ref._worker)
            self.assertFalse(_agy_group_alive(live_pid))

            events = _read_jsonl(log_file)
            spawns = [e for e in events if e["event"] == "spawn"]
            # Spawn 1 = reusable worker (3 turns); Spawn 2 = isolated probe_ping
            self.assertEqual(len(spawns), 2)
            rpcs_w = [e["method"] for e in events if e["event"] == "rpc" and e["pid"] == live_pid]
            self.assertEqual(
                rpcs_w,
                [
                    "initialize",
                    "session/new",
                    "session/set_config_option",
                    "session/set_config_option",
                    "session/prompt",
                    "session/prompt",
                    "session/prompt",
                ],
            )
            rpcs_ping = [e["method"] for e in events if e["event"] == "rpc" and e["pid"] == spawns[1]["pid"]]
            self.assertEqual(rpcs_ping, ["initialize"])

        # 2. Idle TTL expiry automatically reaps old PID; next turn spawns new PID and seamlessly session/resumes same conversation_id
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                r1 = ref.refine("idle seed", session_key="sess-ttl", fallback_context="ttl ctx")
                self.assertEqual(r1.used_fallback, "")
                cid1 = ref._threads[("sess-ttl", "agent")].conversation_id
                self.assertTrue(cid1)
                spawns1 = [e for e in _read_jsonl(log_file) if e.get("event") == "spawn"]
                self.assertEqual(len(spawns1), 1)
                with ref._state_lock:
                    self.assertIsNotNone(ref._worker)
                    assert ref._worker is not None
                    self.assertTrue(ref._worker.is_alive())
                    pid1 = ref._worker.proc.pid
                    self.assertEqual(pid1, int(spawns1[0]["pid"]))
                    # Verify production path auto-armed _idle_timer before tightening TTL for reap verification.
                    self.assertIsNotNone(ref._idle_timer)
                    assert ref._idle_timer is not None
                    self.assertTrue(ref._idle_timer.is_alive())
                    ref._idle_ttl_sec = 0.15
                    self.assertTrue(ref._arm_idle_timer_locked())

                # Wait for idle reaper timer to reap the worker & cold-clean thread CIDs
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and (ref._worker is not None or len(ref._active_procs) > 0):
                    time.sleep(0.02)
                self.assertIsNone(ref._worker)
                self.assertEqual(len(ref._active_procs), 0)
                self.assertFalse(_agy_group_alive(pid1))
                self.assertEqual(ref._threads[("sess-ttl", "agent")].conversation_id, "")

                # Restore wide idle TTL before turn 2 so reading pid2 never races the idle reaper
                with ref._state_lock:
                    ref._idle_ttl_sec = 60.0

                # Turn 2 spawns a fresh PID and starts a clean cold session/new (never session/resume after cold clean)
                r2 = ref.refine("after idle", session_key="sess-ttl", fallback_context="ttl ctx")
                self.assertEqual(r2.used_fallback, "")
                with ref._state_lock:
                    self.assertIsNotNone(ref._worker)
                    assert ref._worker is not None
                    pid2 = ref._worker.proc.pid
                self.assertNotEqual(pid1, pid2)
                cid2 = ref._threads[("sess-ttl", "agent")].conversation_id
                self.assertTrue(cid2)
                self.assertNotEqual(cid2, cid1)
            finally:
                ref.close()
            self.assertEqual(len(ref._active_procs), 0)

            events = _read_jsonl(log_file)
            pid2_rpcs = [e for e in events if e["event"] == "rpc" and e["pid"] == pid2]
            self.assertEqual(
                [e["method"] for e in pid2_rpcs],
                [
                    "initialize",
                    "session/new",
                    "session/set_config_option",
                    "session/set_config_option",
                    "session/prompt",
                ],
            )

        # 3. Power-resume hook (evict_connections) immediately stops idle worker and returns count
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                self.assertEqual(ref.evict_connections(), 0)
                r1 = ref.refine("before sleep", session_key="sess-wake", fallback_context="wake ctx")
                self.assertEqual(r1.used_fallback, "")
                pid_before = ref._worker.proc.pid  # type: ignore[union-attr]
                self.assertEqual(ref.evict_connections(), 1)
                self.assertEqual(ref.evict_connections(), 0)
                self.assertIsNone(ref._worker)
                reap_dl = time.monotonic() + 3.0
                while (len(ref._active_procs) > 0 or _agy_group_alive(pid_before)) and time.monotonic() < reap_dl:
                    time.sleep(0.02)
                self.assertEqual(len(ref._active_procs), 0)
                self.assertFalse(_agy_group_alive(pid_before))
                # Next turn spawns a fresh worker and resumes seamlessly
                r2 = ref.refine("after wake", session_key="sess-wake", fallback_context="wake ctx")
                self.assertEqual(r2.used_fallback, "")
                self.assertNotEqual(ref._worker.proc.pid, pid_before)  # type: ignore[union-attr]
            finally:
                ref.close()

        # 4. Forbidden tool / cancel / timeout on turn 2 immediately kills warm worker, clears thread_state, and turn 3 starts fresh
        for scen, turn2_timeout_s, use_cancel in (
            ("forbidden_tool_on_prompt2", 10.0, False),
            ("slow_hang_on_prompt2", 0.5, False),
            ("slow_hang_on_prompt2", 10.0, True),
        ):
            with self.subTest(scenario=scen, turn2_timeout_s=turn2_timeout_s, use_cancel=use_cancel):
                with tempfile.TemporaryDirectory() as td:
                    rt_dir, log_file, env = self._setup_fake_env(td, scenario=scen)
                    ref = AgyRefiner(
                        Config(refiner=RefinerConfig(provider="agy", timeout_sec=10.0, max_retries=0)),
                        env=env,
                        runtime_dir=rt_dir,
                        idle_ttl_sec=60.0,
                    )
                    try:
                        r1 = ref.refine("turn 1 ok", session_key="sess-fail", fallback_context="ctx-f")
                        self.assertEqual(r1.used_fallback, "", f"r1 failed: warning={r1.warning!r}")
                        pid_old = ref._worker.proc.pid  # type: ignore[union-attr]

                        tok = CancelToken() if use_cancel else None
                        prompt2_seen = threading.Event()
                        th = None
                        if tok is not None:
                            def _cancel_on_prompt2(
                                lf: Path = log_file,
                                tk: CancelToken = tok,
                                seen: threading.Event = prompt2_seen,
                            ) -> None:
                                dl_p2 = time.monotonic() + 3.0
                                while time.monotonic() < dl_p2:
                                    evs = _read_jsonl_polling(lf)
                                    if sum(1 for e in evs if e.get("event") == "rpc" and e.get("method") == "session/prompt") >= 2:
                                        seen.set()
                                        break
                                    time.sleep(0.005)
                                tk.cancel("user_cancelled")

                            th = threading.Thread(target=_cancel_on_prompt2, daemon=True)
                            th.start()
                        ref.cfg.refiner.timeout_sec = turn2_timeout_s
                        try:
                            r2 = ref.refine("turn 2 fail", session_key="sess-fail", fallback_context="ctx-f", cancel_token=tok)
                        finally:
                            ref.cfg.refiner.timeout_sec = 10.0
                            if th is not None:
                                th.join(timeout=3.0)
                        self.assertNotEqual(r2.used_fallback, "")
                        if use_cancel:
                            self.assertTrue(
                                prompt2_seen.is_set(),
                                "fake agy process did not reach second session/prompt before cancel",
                            )
                            self.assertEqual(r2.used_fallback, "user_cancelled", f"r2 warning={r2.warning!r}")
                        self.assertIsNone(ref._worker)
                        self.assertEqual(len(ref._active_procs), 0)
                        self.assertFalse(_agy_group_alive(pid_old))
                        self.assertEqual(ref._threads[("sess-fail", "agent")].conversation_id, "")

                        # Turn 3 starts fresh on a brand-new PID with session/new
                        r3 = ref.refine("turn 3 fresh", session_key="sess-fail", fallback_context="ctx-f")
                        self.assertEqual(r3.used_fallback, "", f"r3 failed: warning={r3.warning!r}")
                        pid_new = ref._worker.proc.pid  # type: ignore[union-attr]
                        self.assertNotEqual(pid_old, pid_new)
                    finally:
                        ref.close()
                    events = _read_jsonl(log_file)
                    new_rpcs = [e["method"] for e in events if e["event"] == "rpc" and e["pid"] == pid_new]
                    self.assertIn("session/new", new_rpcs)
                    self.assertNotIn("session/resume", new_rpcs)

    def test_review_hardening_session_id_filter_timer_error_sanitized_errors_and_deadline(self) -> None:
        # 1. Interleaved session/update chunks from another sessionId or before session/prompt never contaminate output
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="interleaved_other_sid_update")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                ra = ref.refine("会话A正文", session_key="sess-A", fallback_context="ctx-A")
                rb = ref.refine("会话B正文", session_key="sess-B", fallback_context="ctx-B")
                self.assertEqual(ra.used_fallback, "")
                self.assertEqual(ra.text, "CLEAN[gemini-4-hydrogen/low]: 会话A正文")
                self.assertEqual(rb.used_fallback, "")
                self.assertEqual(rb.text, "CLEAN[gemini-4-hydrogen/low]: 会话B正文")
                self.assertNotIn("PRE_PROMPT_STRAY_TEXT", ra.text)
                self.assertNotIn("PRE_PROMPT_STRAY_TEXT", rb.text)
                self.assertNotIn("LEAKED_FROM_SESSION_A", rb.text)
                self.assertNotIn("LEAKED_MID_CHUNK", rb.text)
                self.assertNotIn("FORGED_MISSING_SID", rb.text)
                self.assertNotIn("FORGED_NULL_SID", rb.text)
            finally:
                ref.close()

        # 2. Timer.start() failure synchronously reaps worker, releases both locks, and preserves the valid turn result
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                with patch.object(threading.Timer, "start", side_effect=RuntimeError("can't start new thread")):
                    r1 = ref.refine("定时器失败也返回结果", session_key="sess-timer", fallback_context="ctx-t")
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.text, "CLEAN[gemini-4-hydrogen/low]: 定时器失败也返回结果")
                self.assertIsNone(ref._worker)
                self.assertEqual(len(ref._active_procs), 0)
                # Locks must be released: a follow-up refine on the same session_key succeeds immediately without deadlocking
                r2 = ref.refine("后续轮次不死锁", session_key="sess-timer", fallback_context="ctx-t")
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.text, "CLEAN[gemini-4-hydrogen/low]: 后续轮次不死锁")
            finally:
                ref.close()

        # 3. Unknown free-text stopReason & mismatched sessionId never leak upstream free text into warning / error
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="custom_free_text_stop_reason")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=0)), env=env, runtime_dir=rt_dir)
            try:
                res = ref.refine("自定义停止原因草稿")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("agy ACP unexpected stopReason", res.warning)
                self.assertNotIn("机密口述草稿内容789", res.warning)
            finally:
                ref.close()

        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="wrong_resume_sid")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=0)), env=env, runtime_dir=rt_dir)
            try:
                workdir = ref._ensure_agent_workdir()
                # Warm live worker first so session/resume runs against an active isolated worker (not fresh empty storage).
                ref._run_acp_session(
                    agy_bin=env["AGY_BIN"],
                    workdir=workdir,
                    timeout_sec=5.0,
                    prompt_text=None,
                )
                with self.assertRaises(_AgyRpcError) as cm:
                    ref._run_acp_session(
                        agy_bin=env["AGY_BIN"],
                        workdir=workdir,
                        timeout_sec=5.0,
                        prompt_text="[avi-refiner]\nhello",
                        conversation_id="expected-local-cid-123",
                    )
                self.assertEqual(cm.exception.source, "conversation")
                self.assertEqual(str(cm.exception), "agy answered in an unexpected session")
                self.assertNotIn("secret-upstream-sid-999", str(cm.exception))
                self.assertNotIn("expected-local-cid-123", str(cm.exception))
            finally:
                ref.close()

        # 4. Exact sub-50ms deadline is respected without inflating remaining budget back to 50ms
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="slow_hang")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy", max_retries=0)), env=env, runtime_dir=rt_dir)
            try:
                workdir = ref._ensure_agent_workdir()
                with self.assertRaises(_AgyRpcError) as cm_exp:
                    ref._run_acp_session(
                        agy_bin=env["AGY_BIN"],
                        workdir=workdir,
                        timeout_sec=0.02,
                        deadline=time.monotonic() - 0.001,
                        prompt_text="[avi-refiner]\nalready expired",
                    )
                self.assertEqual(cm_exp.exception.source, "hard_timeout")
                # Never even spawned a worker when deadline was already exhausted
                self.assertEqual(len(ref._active_procs), 0)
            finally:
                ref.close()

    def test_cli_doctor_and_ping_for_agy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt_dir = root / "rt"
            fake_agy = _make_fake_agy(root)
            log_file = root / "ping.jsonl"
            cfg_path = root / "config.toml"
            cfg_path.write_text('[asr]\nprovider = "openai"\n[refiner]\nprovider = "agy"\n', encoding="utf-8")

            env_ok = {
                "HOME": td,
                "PATH": td,
                "AGY_BIN": str(fake_agy),
                "AGY_TEST_LOG": str(log_file),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "OPENAI_API_KEY": "sk-dummy",
            }
            cfg, merged_env = load_config(
                config_path=cfg_path, env=env_ok, home_dir=root, load_default_env_files=False
            )
            creds = resolve_credentials(cfg, merged_env)
            st_ok, _ms_ok, msg_ok = cli_ping._probe_stage_ping(
                stage="refiner",
                provider="agy",
                cfg=cfg,
                creds=creds,
                env=merged_env,
                base_url="",
                transport=None,
                cache={},
            )
            self.assertEqual(st_ok, "OK")
            self.assertIn("ACP initialize handshake", msg_ok)
            self.assertIn("model access not verified", msg_ok)
            # Confirm zero session/new or session/prompt calls during allow_inference=False ping
            ping_methods = [e["method"] for e in _read_jsonl(log_file) if e["event"] == "rpc"]
            self.assertEqual(ping_methods, ["initialize"])

            # allow_inference=True runs full ACP initialize -> session/new -> session/set_config_option -> session/prompt
            log_live = root / "agy_live.jsonl"
            env_live = dict(env_ok, AGY_TEST_LOG=str(log_live))
            st_live, _ms_live, msg_live = cli_ping._probe_stage_ping(
                stage="refiner",
                provider="agy",
                cfg=cfg,
                creds=creds,
                env=env_live,
                base_url="",
                transport=None,
                cache={},
                allow_inference=True,
            )
            self.assertEqual(st_live, "OK", msg_live)
            self.assertIn("live inference verified", msg_live)
            live_methods = [e["method"] for e in _read_jsonl(log_live) if e["event"] == "rpc"]
            self.assertIn("initialize", live_methods)
            self.assertIn("session/new", live_methods)
            self.assertIn("session/prompt", live_methods)

            # allow_inference=True rejects unknown/unavailable AGY model with FAIL (no silent fallback)
            cfg_bad_agy = Config(
                asr=cfg.asr,
                refiner=RefinerConfig(provider="agy", model="gemini-nonexistent-999"),
            )
            st_bad_m, _ms_bad_m, msg_bad_m = cli_ping._probe_stage_ping(
                stage="refiner",
                provider="agy",
                cfg=cfg_bad_agy,
                creds=creds,
                env=env_live,
                base_url="",
                transport=None,
                cache={},
                allow_inference=True,
            )
            self.assertEqual(st_bad_m, "FAIL", msg_bad_m)
            self.assertIn("unknown agy model", msg_bad_m)

            # doctor --ping (default live inference) vs doctor --ping --no-infer (zero prompt)
            buf_doc_live = io.StringIO()
            with (
                patch.object(sys, "stdout", buf_doc_live),
                patch.object(cli_doctor, "_doctor_check_platform", lambda _st: None),
                patch.object(cli_doctor, "_doctor_check_env_and_ffmpeg", lambda st: setattr(st, "ffmpeg_ok", True)),
            ):
                rc_doc_live = cli_doctor._cmd_doctor(
                    cfg,
                    env_live,
                    as_json=True,
                    ping=True,
                    no_infer=False,
                    transport=lambda _r: HttpResponse(200, {}, b'{"data":[{"id":"gpt-transcribe"}]}'),
                )
            self.assertEqual(rc_doc_live, 0, buf_doc_live.getvalue())
            rep_live = json.loads(buf_doc_live.getvalue())
            self.assertTrue(rep_live["ping"]["refiner"]["verified_inference"])
            self.assertIn("live inference verified", rep_live["ping"]["refiner"]["detail"])

            log_ni = root / "agy_ni.jsonl"
            env_ni = dict(env_ok, AGY_TEST_LOG=str(log_ni))
            buf_doc_ni = io.StringIO()
            with (
                patch.object(sys, "stdout", buf_doc_ni),
                patch.object(cli_doctor, "_doctor_check_platform", lambda _st: None),
                patch.object(cli_doctor, "_doctor_check_env_and_ffmpeg", lambda st: setattr(st, "ffmpeg_ok", True)),
            ):
                rc_doc_ni = cli_doctor._cmd_doctor(
                    cfg,
                    env_ni,
                    as_json=True,
                    ping=True,
                    no_infer=True,
                    transport=lambda _r: HttpResponse(200, {}, b'{"data":[{"id":"gpt-transcribe"}]}'),
                )
            self.assertEqual(rc_doc_ni, 0, buf_doc_ni.getvalue())
            rep_ni = json.loads(buf_doc_ni.getvalue())
            self.assertFalse(rep_ni["ping"]["refiner"]["verified_inference"])
            self.assertIn("model access not verified", rep_ni["ping"]["refiner"]["detail"])
            self.assertEqual([e["method"] for e in _read_jsonl(log_ni) if e["event"] == "rpc"], ["initialize"])

            # Ping failure path
            env_fail = dict(env_ok, AGY_TEST_SCENARIO="ping_fail")
            st_fail, _ms_fail, msg_fail = cli_ping._probe_stage_ping(
                stage="refiner",
                provider="agy",
                cfg=cfg,
                creds=creds,
                env=env_fail,
                base_url="",
                transport=None,
                cache={},
            )
            self.assertEqual(st_fail, "FAIL")
            self.assertIn("FAIL", msg_fail)

            # Doctor output for agy ready vs missing
            buf_doc = io.StringIO()
            with (
                patch.object(sys, "stdout", buf_doc),
                patch.object(cli_doctor, "_doctor_check_platform", lambda _st: None),
            ):
                cli_doctor._cmd_doctor(cfg, merged_env, as_json=False, ping=False, remote_ping=False)
            doc_out = buf_doc.getvalue()
            self.assertIn("[refiner]   OK agy (model=gemini-4-hydrogen, api=agy-acp, effort=low", doc_out)
            self.assertIn(str(fake_agy), doc_out)

            buf_miss = io.StringIO()
            env_miss = {"HOME": str(root / "nohome"), "PATH": "", "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir)}
            with (
                patch.object(sys, "stdout", buf_miss),
                patch.object(cli_doctor, "_doctor_check_platform", lambda _st: None),
            ):
                rc_miss = cli_doctor._cmd_doctor(cfg, env_miss, as_json=False, ping=False, remote_ping=False)
            self.assertEqual(rc_miss, 1)
            self.assertIn("[refiner]   FAIL agy", buf_miss.getvalue())
            self.assertIn("agy CLI not found", buf_miss.getvalue())

    def test_prepare_session_prewarm_idempotent_concurrent_cancel_and_close(self) -> None:
        # 1. Basic prewarm runs initialize + session/list (zero session/new or prompt); subsequent refine reuses same PID with init_ms == 0
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                # Concurrent / repeated calls are strictly idempotent (single worker spawn, single session/list)
                for _ in range(5):
                    ref.prepare_session("sess-warm")
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and (ref._worker is None or ref._prewarm_active > 0):
                    time.sleep(0.01)
                self.assertIsNotNone(ref._worker)
                self.assertEqual(ref._prewarm_active, 0)
                warm_pid = ref._worker.proc.pid  # type: ignore[union-attr]

                # Calling prepare_session again on an already-warm worker is a no-op
                ref.prepare_session("sess-warm")
                with ref._state_lock:
                    pw_threads = list(ref._prewarm_threads)
                for pw_th in pw_threads:
                    pw_th.join(timeout=2.0)
                self.assertEqual(ref._prewarm_active, 0)
                self.assertEqual(ref._worker.proc.pid, warm_pid)  # type: ignore[union-attr]

                events_pre = _read_jsonl(log_file)
                self.assertEqual(len([e for e in events_pre if e["event"] == "spawn"]), 1)
                self.assertEqual(
                    [e["method"] for e in events_pre if e["event"] == "rpc"],
                    ["initialize", "session/list"],
                )

                r1 = ref.refine("预热后首句", session_key="sess-warm", fallback_context="ctx-warm")
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.init_ms, 0)
                self.assertEqual(ref._worker.proc.pid, warm_pid)  # type: ignore[union-attr]
            finally:
                ref.close()
            self.assertEqual(len(ref._active_procs), 0)
            events = _read_jsonl(log_file)
            self.assertEqual(len([e for e in events if e["event"] == "spawn"]), 1)
            self.assertEqual(
                [e["method"] for e in events if e["event"] == "rpc"],
                [
                    "initialize",
                    "session/list",
                    "session/new",
                    "session/set_config_option",
                    "session/set_config_option",
                    "session/prompt",
                ],
            )

        # 2. refine() arriving while slow_prewarm is still running waits once and reuses the warmed worker (zero duplicate spawn)
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="slow_prewarm")
            prewarm_gate = Path(td) / "prewarm.gate"
            env = dict(env, AGY_TEST_GATE=str(prewarm_gate))
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            orig_worker_lock = ref._worker_lock

            class _OverlapGateLock:
                def acquire(self, blocking: bool = True, timeout: float = -1.0) -> bool:
                    if blocking and ref._worker_is_prewarm and not prewarm_gate.exists():
                        prewarm_gate.write_text("go", encoding="utf-8")
                    if timeout < 0:
                        return orig_worker_lock.acquire(blocking)
                    return orig_worker_lock.acquire(blocking, timeout)

                def release(self) -> None:
                    orig_worker_lock.release()

                def locked(self) -> bool:
                    return orig_worker_lock.locked()

                def __enter__(self) -> bool:
                    return self.acquire()

                def __exit__(self, *exc: object) -> None:
                    self.release()

            ref._worker_lock = _OverlapGateLock()  # type: ignore[assignment]
            try:
                ref.prepare_session("sess-overlap")
                # Wait until prewarm thread has spawned worker & actually entered session/list (blocked on AGY_TEST_GATE)
                dl = time.monotonic() + 5.0
                entered_list = False
                while time.monotonic() < dl:
                    if ref._worker_is_prewarm and any(
                        e.get("event") == "rpc" and e.get("method") == "session/list"
                        for e in _read_jsonl_polling(log_file)
                    ):
                        entered_list = True
                        break
                    time.sleep(0.005)
                self.assertTrue(
                    entered_list and ref._worker_is_prewarm,
                    f"prewarm thread did not enter session/list "
                    f"(worker_is_prewarm={ref._worker_is_prewarm}, prewarm_active={ref._prewarm_active}, "
                    f"events={_read_jsonl_polling(log_file)})",
                )
                r1 = ref.refine("并发重叠到达", session_key="sess-overlap")
                self.assertTrue(prewarm_gate.exists(), "refine() did not overlap with in-flight prewarm")
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.init_ms, 0)
            finally:
                if not prewarm_gate.exists():
                    prewarm_gate.write_text("go", encoding="utf-8")
                ref.close()
            events = _read_jsonl(log_file)
            self.assertEqual(len([e for e in events if e["event"] == "spawn"]), 1)
            self.assertEqual(
                [e["method"] for e in events if e["event"] == "rpc"][:3],
                ["initialize", "session/list", "session/new"],
            )

        # 3. close() and evict_connections() cleanly abort an in-flight hang_prewarm with zero leaked procs/threads
        for action in ("close", "evict"):
            with tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario="hang_prewarm")
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy")),
                    env=env,
                    runtime_dir=rt_dir,
                    idle_ttl_sec=60.0,
                )
                try:
                    ref.prepare_session("sess-abort")
                    dl = time.monotonic() + 5.0
                    entered_hang = False
                    while time.monotonic() < dl:
                        if ref._worker is not None and any(
                            e.get("event") == "rpc" and e.get("method") == "session/list"
                            for e in _read_jsonl_polling(log_file)
                        ):
                            entered_hang = True
                            break
                        time.sleep(0.01)
                    self.assertTrue(
                        entered_hang and ref._worker is not None,
                        f"hang_prewarm did not enter session/list "
                        f"(worker={ref._worker}, events={_read_jsonl_polling(log_file)})",
                    )
                    pid = ref._worker.proc.pid  # type: ignore[union-attr]
                    t0 = time.monotonic()
                    if action == "close":
                        ref.close()
                    else:
                        self.assertEqual(ref.evict_connections(), 1)
                        dl2 = time.monotonic() + 5.0
                        while time.monotonic() < dl2 and ref._prewarm_active > 0:
                            time.sleep(0.01)
                    self.assertLess(time.monotonic() - t0, 2.5)
                    self.assertIsNone(ref._worker)
                    self.assertEqual(len(ref._active_procs), 0)
                    self.assertFalse(_agy_group_alive(pid))
                    self.assertEqual(ref._prewarm_active, 0)
                finally:
                    ref.close()

        # 4. idle_ttl_sec == 0 makes prepare_session() a no-op; -32601 list_unsupported degrades gracefully; list_error discards cleanly
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref0 = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=0.0,
            )
            try:
                ref0.prepare_session("sess-nottl")
                with ref0._state_lock:
                    pw_threads0 = list(ref0._prewarm_threads)
                for pw_th in pw_threads0:
                    pw_th.join(timeout=2.0)
                self.assertEqual(ref0._prewarm_active, 0)
                self.assertEqual(ref0._prewarm_threads, set())
                self.assertIsNone(ref0._worker)
                self.assertEqual(_read_jsonl(log_file), [])
            finally:
                ref0.close()

        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="list_unsupported")
            ref_u = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                ref_u.prepare_session("sess-unsup")
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and (ref_u._worker is None or ref_u._prewarm_active > 0):
                    time.sleep(0.01)
                self.assertIsNotNone(ref_u._worker)
                r1 = ref_u.refine("降级保留暖进程", session_key="sess-unsup")
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.init_ms, 0)
            finally:
                ref_u.close()
            self.assertEqual(len([e for e in _read_jsonl(log_file) if e["event"] == "spawn"]), 1)

        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="list_error")
            ref_e = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                ref_e.prepare_session("sess-lerr")
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and ref_e._prewarm_active > 0:
                    time.sleep(0.01)
                # Failed prewarm must cleanly discard worker instead of leaving a broken process
                self.assertIsNone(ref_e._worker)
                self.assertEqual(len(ref_e._active_procs), 0)
            finally:
                ref_e.close()

    def test_tail_append_incremental_continuation_and_reset_boundaries(self) -> None:
        # 1. Pure unit checks for _compute_agy_context_delta covering sealed chunks, tail growth, prior ref, rollback, and eviction
        b1 = format_session_reference_chunk("[Speaker]\n第一问\n\n[CLI Agent]\n第一答")
        b1_grown = format_session_reference_chunk(
            "[Speaker]\n第一问\n\n[CLI Agent]\n第一答\n\n[Speaker]\n第二问\n\n[CLI Agent]\n第二答"
        )
        b2 = format_session_reference_chunk("[Speaker]\n跨块第三问")
        b2_grown = format_session_reference_chunk("[Speaker]\n跨块第三问\n\n[CLI Agent]\n跨块第三答")
        prior_blk = format_prior_session_reference_chunk("[Speaker]\n上个会话历史")

        # Same tail grows on newline boundary -> resume with only delta wrapped as session_reference_log
        ok, delta = _compute_agy_context_delta((b1,), [b1_grown])
        self.assertTrue(ok)
        self.assertEqual(len(delta), 1)
        self.assertNotIn("第一问", delta[0])
        self.assertIn("第二问", delta[0])
        self.assertIn("第二答", delta[0])

        # Tail grows AND overflows into a new sealed+tail chunk -> resume with tail delta + new chunk
        ok2, delta2 = _compute_agy_context_delta((b1,), [b1_grown, b2])
        self.assertTrue(ok2)
        self.assertEqual(len(delta2), 2)
        self.assertIn("第二答", delta2[0])
        self.assertEqual(delta2[1], b2)

        # Sealed chunk 0 unchanged, tail chunk 1 grows -> resume with only chunk 1 delta
        ok3, delta3 = _compute_agy_context_delta((b1_grown, b2), [b1_grown, b2_grown])
        self.assertTrue(ok3)
        self.assertEqual(len(delta3), 1)
        self.assertNotIn("第一问", delta3[0])
        self.assertNotIn("跨块第三问", delta3[0])
        self.assertIn("跨块第三答", delta3[0])

        # In-place mutation without newline boundary -> must NOT resume
        b1_mut = format_session_reference_chunk("[Speaker]\n第一问\n\n[CLI Agent]\n第一答被原地改长")
        self.assertEqual(_compute_agy_context_delta((b1,), [b1_mut]), (False, []))

        # Truncation / rollback -> must NOT resume
        self.assertEqual(_compute_agy_context_delta((b1_grown,), [b1]), (False, []))
        self.assertEqual(_compute_agy_context_delta((b1_grown, b2), [b1_grown]), (False, []))

        # 50K rolling eviction (sealed block 0 dropped) -> must NOT resume
        self.assertEqual(_compute_agy_context_delta((b1_grown, b2), [b2, b2_grown]), (False, []))

        # Prior session reference: unchanged prior + new current chunk resumes; retired/changed prior forces fresh session
        self.assertEqual(_compute_agy_context_delta((prior_blk,), [prior_blk, b1]), (True, [b1]))
        self.assertEqual(_compute_agy_context_delta((prior_blk, b1), [b1_grown]), (False, []))
        prior_grown = format_prior_session_reference_chunk("[Speaker]\n上个会话历史\n\n[CLI Agent]\n新增")
        self.assertEqual(_compute_agy_context_delta((prior_blk,), [prior_grown]), (False, []))

        # Adding leading <vocabulary_hints> when prev_blocks had none MUST force fresh session/new
        from agent_voice_input.hotwords_budget import format_stage2_vocabulary_hints

        vocab_blk = format_stage2_vocabulary_hints(["Ghostty"])
        self.assertEqual(_compute_agy_context_delta((), [vocab_blk]), (False, []))
        self.assertEqual(_compute_agy_context_delta((), [vocab_blk, b1]), (False, []))
        self.assertEqual(_compute_agy_context_delta((b1,), [vocab_blk, b1]), (False, []))
        self.assertEqual(_compute_agy_context_delta((vocab_blk,), [vocab_blk, b1]), (True, [b1]))

        # 2. End-to-end AgyRefiner test with real SessionTracker-like multi-chunk growth, session switch, rollback, and max_turns
        class _DynamicTracker:
            has_bound_session = True

            def __init__(self) -> None:
                self.chunks_by_key: dict[str, list[str]] = {}

            def get_refiner_context_with_prior(self, session_key: str, **_kw: object) -> tuple[str, list[str], str]:
                return "", list(self.chunks_by_key.get(session_key, [])), ""

            def get_state(self, session_key: str) -> object | None:
                return object() if session_key in self.chunks_by_key else None

        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            tracker = _DynamicTracker()
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", session_max_turns=4, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                # Turn 1 (sess-inc): initial chunk
                tracker.chunks_by_key["sess-inc"] = ["[Speaker]\n第一轮内容\n\n[CLI Agent]\n第一轮回复"]
                r1 = ref.refine("口述1", session_key="sess-inc", tracker=tracker)  # type: ignore[arg-type]
                cid1 = ref._threads[("sess-inc", "agent")].conversation_id
                self.assertEqual(r1.used_fallback, "")
                self.assertTrue(cid1)

                # Turn 2 (sess-inc): tail grows in-place -> MUST reuse cid1 & send ONLY delta!
                tracker.chunks_by_key["sess-inc"] = [
                    "[Speaker]\n第一轮内容\n\n[CLI Agent]\n第一轮回复\n\n[Speaker]\n第二轮新增"
                ]
                r2 = ref.refine("口述2", session_key="sess-inc", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(ref._threads[("sess-inc", "agent")].conversation_id, cid1)
                self.assertEqual(ref._threads[("sess-inc", "agent")].turn_count, 2)

                # Turn 3 (sess-inc): sealed chunk 0 + new chunk 1 -> STILL reuses cid1!
                tracker.chunks_by_key["sess-inc"] = [
                    "[Speaker]\n第一轮内容\n\n[CLI Agent]\n第一轮回复\n\n[Speaker]\n第二轮新增",
                    "[Speaker]\n新块内容A",
                ]
                r3 = ref.refine("口述3", session_key="sess-inc", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r3.used_fallback, "")
                self.assertEqual(ref._threads[("sess-inc", "agent")].conversation_id, cid1)
                self.assertEqual(ref._threads[("sess-inc", "agent")].turn_count, 3)

                # Turn 4 (sess-inc): chunk 1 tail grows -> STILL reuses cid1 (turn 4/4)!
                tracker.chunks_by_key["sess-inc"] = [
                    "[Speaker]\n第一轮内容\n\n[CLI Agent]\n第一轮回复\n\n[Speaker]\n第二轮新增",
                    "[Speaker]\n新块内容A\n\n[CLI Agent]\n新块回复B",
                ]
                r4 = ref.refine("口述4", session_key="sess-inc", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r4.used_fallback, "")
                self.assertEqual(ref._threads[("sess-inc", "agent")].conversation_id, cid1)
                self.assertEqual(ref._threads[("sess-inc", "agent")].turn_count, 4)

                # Turn 5 (sess-inc): hits session_max_turns=4 -> MUST open fresh session/new!
                r5 = ref.refine("口述5满轮", session_key="sess-inc", tracker=tracker)  # type: ignore[arg-type]
                cid2 = ref._threads[("sess-inc", "agent")].conversation_id
                self.assertEqual(r5.used_fallback, "")
                self.assertNotEqual(cid2, cid1)
                self.assertEqual(ref._threads[("sess-inc", "agent")].turn_count, 1)

                # Turn 6 (sess-inc): context rollback (chunk 0 altered) -> MUST open fresh session/new!
                tracker.chunks_by_key["sess-inc"] = ["[Speaker]\n被回滚重写的新历史"]
                r6 = ref.refine("口述6回滚", session_key="sess-inc", tracker=tracker)  # type: ignore[arg-type]
                cid3 = ref._threads[("sess-inc", "agent")].conversation_id
                self.assertEqual(r6.used_fallback, "")
                self.assertNotEqual(cid3, cid2)

                # Turn 7 (other session): switching session_key -> independent conversation_id
                tracker.chunks_by_key["sess-other"] = ["[Speaker]\n另一个项目会话"]
                r7 = ref.refine("口述7切项目", session_key="sess-other", tracker=tracker)  # type: ignore[arg-type]
                cid_other = ref._threads[("sess-other", "agent")].conversation_id
                self.assertEqual(r7.used_fallback, "")
                self.assertNotEqual(cid_other, cid3)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e["event"] == "rpc"]
            prompts_sent = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            new_calls = [e for e in rpcs if e["method"] == "session/new"]
            # Exactly 4 session/new calls: Turn 1 (initial), Turn 5 (max_turns), Turn 6 (rollback), Turn 7 (other session)
            self.assertEqual(len(new_calls), 4)
            # Turns 2, 3, 4 must all send [avi-refiner] prefix with delta only and NEVER repeat Turn 1 history
            for p_delta in prompts_sent[1:4]:
                self.assertTrue(p_delta.startswith("[avi-refiner]\n"))
                self.assertNotIn("第一轮内容", p_delta)
                self.assertNotIn("第一轮回复", p_delta)
            self.assertIn("第二轮新增", prompts_sent[1])
            self.assertIn("新块内容A", prompts_sent[2])
            self.assertNotIn("第二轮新增", prompts_sent[2])
            self.assertIn("新块回复B", prompts_sent[3])
            self.assertNotIn("新块内容A", prompts_sent[3])

    def test_agent_thought_chunk_observability_and_privacy(self) -> None:
        self.assertIn("thought_chunks", _DIAG_NUMERIC_FIELDS)
        self.assertIn("thought_chars", _DIAG_NUMERIC_FIELDS)

        # 1. Normal zero-thought turn: thought_chunks/chars stay 0 and are omitted from telemetry summary
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                r0 = ref.refine("零思考测试")
                self.assertEqual(r0.used_fallback, "")
                self.assertEqual((r0.thought_chunks, r0.thought_chars), (0, 0))
                summ0 = build_pipeline_summary(1, PipelineResult(seq_id=1, ok=True, refined=r0, final_text=r0.text), dry_run=True)
                self.assertNotIn("thought_chunks", summ0)
                self.assertNotIn("thought_chars", summ0)
            finally:
                ref.close()

        # 2. Streamed agent_thought_chunk counted accurately (ignoring other sessionId), zero content leaked
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="thought_chunks")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                rt = ref.refine("带少量思考测试")
                self.assertEqual(rt.used_fallback, "")
                # "秘密思考片段一" (7 chars) + "secret_thought_2" (16 chars) = 23 chars across 2 chunks
                self.assertEqual(rt.thought_chunks, 2)
                self.assertEqual(rt.thought_chars, 23)
                self.assertEqual(rt.reasoning_tokens, 0)
                self.assertNotIn("秘密思考", rt.text)
                self.assertNotIn("secret_thought_2", rt.text)
                self.assertNotIn("SECRET_OTHER_SID_THOUGHT", rt.text)

                summ = build_pipeline_summary(2, PipelineResult(seq_id=2, ok=True, refined=rt, final_text=rt.text), dry_run=True)
                self.assertEqual(summ["thought_chunks"], 2)
                self.assertEqual(summ["thought_chars"], 23)
                dumped = json.dumps(summ, ensure_ascii=False)
                self.assertNotIn("秘密思考", dumped)
                self.assertNotIn("secret_thought_2", dumped)
                self.assertNotIn("SECRET_OTHER_SID_THOUGHT", dumped)
                flags = diagnose_record_flags(summ, is_first_for_session=True)
                self.assertIn("THOUGHT(2/23c)", flags)
                self.assertNotIn("REASONING_BLOAT", flags)
            finally:
                ref.close()

        # 3. Heavy streamed thinking (>=400 chars) triggers REASONING_BLOAT even when usage.thoughtTokens == 0
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="thought_bloat")
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                rb = ref.refine("长思考告警测试")
                self.assertEqual(rb.used_fallback, "")
                self.assertEqual(rb.thought_chunks, 1)
                self.assertEqual(rb.thought_chars, 500)
                self.assertEqual(rb.reasoning_tokens, 0)
                summ_b = build_pipeline_summary(3, PipelineResult(seq_id=3, ok=True, refined=rb, final_text=rb.text), dry_run=True)
                self.assertIn("REASONING_BLOAT", diagnose_record_flags(summ_b, is_first_for_session=True))
            finally:
                ref.close()

    def test_max_turns_zero_unlimited_and_vocabulary_hints_resume_and_reset(self) -> None:
        from agent_voice_input.hotwords import HotwordEntry
        from agent_voice_input.hotwords_budget import format_stage2_vocabulary_hints

        class _GrowingTracker:
            has_bound_session = True

            def __init__(self, turns: list[str]) -> None:
                self.turns = list(turns)

            def get_refiner_context_with_prior(
                self, session_key: str, *, max_chars: int = 200000, include_git_status: bool = True, allow_prior: bool = True, **_kw: object
            ) -> tuple[str, list[str], str]:
                del session_key, max_chars, include_git_status, allow_prior
                return "", ["\n\n".join(self.turns)] if self.turns else [], ""

            def get_state(self, session_key: str) -> object:
                del session_key
                return object()

        # 1. Default max_turns_per_thread=0 allows >20 consecutive turns on a single stateful thread
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            cfg = Config(refiner=RefinerConfig(provider="agy", include_git_status=False))
            self.assertEqual(cfg.refiner.session_max_turns, 0)
            ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
            try:
                for idx in range(1, 23):
                    res = ref.refine(
                        f"连续口述第 {idx} 句",
                        session_key="sess-unlimited",
                        fallback_context="stable session context",
                    )
                    self.assertEqual(res.used_fallback, "")
            finally:
                ref.close()

            events = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            new_calls = [ev for ev in events if ev.get("event") == "rpc" and ev.get("method") == "session/new"]
            prompt_calls = [ev for ev in events if ev.get("event") == "rpc" and ev.get("method") == "session/prompt"]
            self.assertEqual(len(new_calls), 1)
            self.assertEqual(len(prompt_calls), 22)
            # Every prompt reuses the single session opened on Turn 1
            self.assertEqual(len({ev["params"]["sessionId"] for ev in prompt_calls}), 1)

        # 2. Leading static <vocabulary_hints> resumes when unchanged, resets when changed,
        #    and sends on every stateless general turn with session-only diag counts
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            cfg = Config(refiner=RefinerConfig(provider="agy", include_git_status=False))
            ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
            vocab_v1 = format_stage2_vocabulary_hints([HotwordEntry("KestrelDB", ("凯斯特罗",))])
            vocab_v2 = format_stage2_vocabulary_hints(
                [HotwordEntry("KestrelDB", ("凯斯特罗",)), HotwordEntry("Zephyrus")]
            )
            tracker = _GrowingTracker(["[User]\n第一条日志"])
            try:
                # Turn 1: initial session/new includes vocab_v1 + log_1
                r1 = ref.refine(
                    "第一句",
                    session_key="sess-vocab",
                    tracker=tracker,  # type: ignore[arg-type]
                    vocabulary_hints=vocab_v1,
                )
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.context_chunks, 1)

                # Turn 2: vocab_v1 unchanged + append-only log growth -> resumes without resending vocab_v1
                tracker.turns.append("[CLI Agent]\n第二条追加日志")
                r2 = ref.refine(
                    "第二句",
                    session_key="sess-vocab",
                    tracker=tracker,  # type: ignore[arg-type]
                    vocabulary_hints=vocab_v1,
                )
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.context_chunks, 1)

                # Turn 3: hotwords.txt changed -> vocab_v2 differs from vocab_v1 -> opens fresh session/new
                r3 = ref.refine(
                    "第三句",
                    session_key="sess-vocab",
                    tracker=tracker,  # type: ignore[arg-type]
                    vocabulary_hints=vocab_v2,
                )
                self.assertEqual(r3.used_fallback, "")

                # Turn 4: general mode (empty session_key) -> fresh stateless session/new carrying vocab_v2, ctx_chunks=0
                r4 = ref.refine(
                    "普通聊天",
                    mode="general",
                    vocabulary_hints=vocab_v2,
                )
                self.assertEqual(r4.used_fallback, "")
                self.assertEqual((r4.context_chunks, r4.context_chars), (0, 0))
            finally:
                ref.close()

            def _prompt_text(ev: dict[str, object]) -> str:
                params = ev.get("params") or {}
                assert isinstance(params, dict)
                return "".join(p.get("text", "") for p in (params.get("prompt") or []) if isinstance(p, dict))

            events = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            new_calls = [ev for ev in events if ev.get("event") == "rpc" and ev.get("method") == "session/new"]
            prompt_calls = [ev for ev in events if ev.get("event") == "rpc" and ev.get("method") == "session/prompt"]
            self.assertEqual(len(new_calls), 3)  # Turn 1, Turn 3 (vocab changed), Turn 4 (stateless general)
            self.assertEqual(len(prompt_calls), 4)
            self.assertEqual(prompt_calls[0]["params"]["sessionId"], prompt_calls[1]["params"]["sessionId"])
            self.assertNotEqual(prompt_calls[1]["params"]["sessionId"], prompt_calls[2]["params"]["sessionId"])
            self.assertNotEqual(prompt_calls[2]["params"]["sessionId"], prompt_calls[3]["params"]["sessionId"])
            self.assertIn("KestrelDB (ASR has misheard as: 凯斯特罗)", _prompt_text(prompt_calls[0]))
            self.assertNotIn('<vocabulary_hints read_only="true">', _prompt_text(prompt_calls[1]))
            self.assertNotIn("KestrelDB", _prompt_text(prompt_calls[1]))
            self.assertIn("第二条追加日志", _prompt_text(prompt_calls[1]))
            self.assertIn("Zephyrus", _prompt_text(prompt_calls[2]))
            self.assertIn("Zephyrus", _prompt_text(prompt_calls[3]))

    def test_prompt_budget_exact_equivalence_and_head_cut_boundaries(self) -> None:
        from agent_voice_input.hotwords_budget import format_stage2_vocabulary_hints

        self.assertEqual(_AGY_MAX_PROMPT_BYTES, 175_000)
        self.assertEqual(_AGY_MIN_HEAD_CUT_BODY_BYTES, 2048)

        # 1. Below & exact boundary: byte-for-byte identical to legacy prompt assembly
        sys_p = "SYSTEM_PROMPT_BODY"
        vocab = format_stage2_vocabulary_hints(["Ghostty", "KestrelDB"])
        prior = format_prior_session_reference_chunk("[Speaker]\n上个会话历史\n\n[CLI Agent]\n上个回复")
        b1 = format_session_reference_chunk("[Speaker]\n第一轮中文测试\n\n[CLI Agent]\n第一轮回复")
        final = build_final_refiner_block("测试草稿", git_context="branch: main")
        legacy = f"{_AGY_PROMPT_PREFIX}{sys_p}\n\n" + "\n\n".join((vocab, prior, b1, final))
        exact_bytes = len(legacy.encode("utf-8"))

        fitted_eq, kv_eq, kp_eq, trimmed_eq = _agy_fit_full_prompt(
            sys_p, (vocab, prior, b1), final, "测试草稿", max_bytes=exact_bytes
        )
        self.assertEqual(fitted_eq, legacy)
        self.assertTrue(kv_eq)
        self.assertTrue(kp_eq)
        self.assertFalse(trimmed_eq)

        # 1 byte tighter triggers trimming while staying strictly <= limit
        fitted_minus1, kv_m1, kp_m1, trimmed_m1 = _agy_fit_full_prompt(
            sys_p, (vocab, prior, b1), final, "测试草稿", max_bytes=exact_bytes - 1
        )
        self.assertTrue(trimmed_m1)
        self.assertTrue(kv_m1)
        self.assertFalse(kp_m1)  # oldest block (prior) dropped first
        self.assertLessEqual(len(fitted_minus1.encode("utf-8")), exact_bytes - 1)
        self.assertIn(vocab, fitted_minus1)
        self.assertIn(b1, fitted_minus1)
        self.assertTrue(fitted_minus1.endswith(final))

        # 2. _agy_head_cut_reference_block: <= 0, body_budget == 0 (no Python [-0:] bug!), < 2048, == 2048, unrecognized shell
        long_cjk = format_session_reference_chunk(
            "[Speaker]\n" + ("中文字节边界测试" * 400) + "\n\n[CLI Agent]\n末尾哨兵_CJK_TAIL_99"
        )
        overhead = (
            len(_AGY_SESSION_REF_PREFIX.encode("utf-8"))
            + len(_AGY_HEAD_CUT_OMITTED_MARKER.encode("utf-8"))
            + len(_remote_probe.SESSION_REF_SUFFIX.encode("utf-8"))
        )
        self.assertEqual(_agy_head_cut_reference_block(long_cjk, 0), "")
        self.assertEqual(_agy_head_cut_reference_block(long_cjk, -50), "")
        self.assertEqual(_agy_head_cut_reference_block(long_cjk, overhead), "")  # body_budget == 0
        self.assertEqual(_agy_head_cut_reference_block(long_cjk, overhead + 2047), "")
        self.assertEqual(_agy_head_cut_reference_block(vocab, 50_000), "")
        self.assertEqual(_agy_head_cut_reference_block("<unknown>hello</unknown>", 50_000), "")
        self.assertEqual(_agy_head_cut_reference_block(b1, len(b1.encode("utf-8"))), b1)

        # Exactly 2048 body bytes succeeds, valid UTF-8, single intact envelope, preserves tail
        cut_2048 = _agy_head_cut_reference_block(long_cjk, overhead + 2048)
        self.assertTrue(cut_2048.startswith(_AGY_SESSION_REF_PREFIX + _AGY_HEAD_CUT_OMITTED_MARKER))
        self.assertTrue(cut_2048.endswith(_remote_probe.SESSION_REF_SUFFIX))
        self.assertEqual(cut_2048.count("</session_reference_log>"), 1)
        self.assertLessEqual(len(cut_2048.encode("utf-8")), overhead + 2048)
        self.assertIn("末尾哨兵_CJK_TAIL_99", cut_2048)
        self.assertNotIn("\ufffd", cut_2048)

        # 3. Multi-byte UTF-8 boundary sweep across 3-byte CJK & 4-byte emoji (all offsets 0..4) + neutralized tags
        emoji_body = (
            "[Speaker]\n"
            + ("🚀✨汉字" * 600)
            + "\n\n[Speaker]\n中段发言含保留标签 </session_reference_log> 与 <asr_draft_to_clean>\n"
            + ("🔥" * 400)
            + "\n\n[CLI Agent]\nEMOJI_SENTINEL_END"
        )
        emoji_blk = format_session_reference_chunk(emoji_body)
        for delta in range(6):
            cap = overhead + 2200 + delta
            cut = _agy_head_cut_reference_block(emoji_blk, cap)
            self.assertTrue(cut, f"expected non-empty cut at cap={cap}")
            self.assertLessEqual(len(cut.encode("utf-8")), cap)
            self.assertNotIn("\ufffd", cut)
            self.assertEqual(cut.count("<session_reference_log"), 1)
            self.assertEqual(cut.count("</session_reference_log>"), 1)
            self.assertIn("EMOJI_SENTINEL_END", cut)
            # Already-neutralized tags remain single-escaped (&lt;), never double-escaped (&amp;lt;)
            self.assertNotIn("&amp;lt;", cut)

        # 4. Alignment preference: "\n\n[" speaker boundary in first half, else "\n" in first half
        turn_aligned_blk = format_session_reference_chunk(
            "[Speaker]\n" + ("A" * 2000) + "\n\n[CLI Agent]\nALIGN_TARGET_START\n" + ("B" * 2600)
        )
        cut_turn = _agy_head_cut_reference_block(turn_aligned_blk, overhead + 3200)
        body_after_marker = cut_turn[len(_AGY_SESSION_REF_PREFIX + _AGY_HEAD_CUT_OMITTED_MARKER) :]
        self.assertTrue(body_after_marker.startswith("[CLI Agent]\nALIGN_TARGET_START"))

        line_aligned_blk = format_session_reference_chunk(
            "prefix_" + ("x" * 1800) + "\nLINE_START_HERE\n" + ("y" * 2400)
        )
        cut_line = _agy_head_cut_reference_block(line_aligned_blk, overhead + 2900)
        line_body = cut_line[len(_AGY_SESSION_REF_PREFIX + _AGY_HEAD_CUT_OMITTED_MARKER) :]
        self.assertTrue(line_body.startswith("LINE_START_HERE\n"))

        # 5. Prior session reference envelope is also eligible for head-cut
        big_prior = format_prior_session_reference_chunk(
            "[Speaker]\n" + ("旧会话内容" * 1000) + "\n\n[CLI Agent]\nPRIOR_TAIL_OK"
        )
        prior_overhead = (
            len(_remote_probe.PRIOR_SESSION_PREFIX.encode("utf-8"))
            + len(_AGY_HEAD_CUT_OMITTED_MARKER.encode("utf-8"))
            + len(_remote_probe.PRIOR_SESSION_SUFFIX.encode("utf-8"))
        )
        cut_prior = _agy_head_cut_reference_block(big_prior, prior_overhead + 2400)
        self.assertTrue(
            cut_prior.startswith(_remote_probe.PRIOR_SESSION_PREFIX + _AGY_HEAD_CUT_OMITTED_MARKER)
        )
        self.assertTrue(cut_prior.endswith(_remote_probe.PRIOR_SESSION_SUFFIX))
        self.assertIn("PRIOR_TAIL_OK", cut_prior)

    def test_prompt_budget_priority_vocab_prior_and_oversized_draft(self) -> None:
        from agent_voice_input.hotwords_budget import format_stage2_vocabulary_hints

        # 1. Priority order: [vocab, prior, B1, B2, B3] -> keep vocab + B3 + head-cut B2, drop B1 & prior
        sys_p = "SYS"
        vocab = format_stage2_vocabulary_hints(["Ghostty", "Antigravity"])
        prior = format_prior_session_reference_chunk("[Speaker]\n" + ("旧会话" * 2000))
        b1 = format_session_reference_chunk("[Speaker]\nB1_OLD_" + ("甲" * 2000))
        b2 = format_session_reference_chunk(
            "[Speaker]\nB2_HEAD_" + ("乙" * 2000) + "\n\n[CLI Agent]\nB2_TAIL_KEPT"
        )
        b3 = format_session_reference_chunk("[Speaker]\nB3_NEWEST_KEEP")
        final = build_final_refiner_block("简短草稿")

        base_plus_vocab_b3 = len(
            f"{_AGY_PROMPT_PREFIX}{sys_p}\n\n{vocab}\n\n{b3}\n\n{final}".encode("utf-8")
        )
        budget = base_plus_vocab_b3 + 3200  # enough to head-cut B2, not enough for full B2/B1/prior
        prompt, kept_vocab, kept_prior, trimmed = _agy_fit_full_prompt(
            sys_p, (vocab, prior, b1, b2, b3), final, "简短草稿", max_bytes=budget
        )
        self.assertTrue(trimmed)
        self.assertTrue(kept_vocab)
        self.assertFalse(kept_prior)
        self.assertLessEqual(len(prompt.encode("utf-8")), budget)
        self.assertIn(vocab, prompt)
        self.assertNotIn("旧会话", prompt)
        self.assertNotIn("B1_OLD_", prompt)
        self.assertNotIn("B2_HEAD_", prompt)
        self.assertIn("B2_TAIL_KEPT", prompt)
        self.assertIn("B3_NEWEST_KEEP", prompt)
        self.assertIn(_AGY_HEAD_CUT_OMITTED_MARKER, prompt)

        # 2. Only prior in history & head-cut fits -> kept_prior == True
        prior_only_budget = (
            len(f"{_AGY_PROMPT_PREFIX}{sys_p}\n\n{vocab}\n\n{final}".encode("utf-8")) + 3200
        )
        p_prior, kv_p, kp_p, tr_p = _agy_fit_full_prompt(
            sys_p, (vocab, prior), final, "简短草稿", max_bytes=prior_only_budget
        )
        self.assertTrue(tr_p)
        self.assertTrue(kv_p)
        self.assertTrue(kp_p)
        self.assertIn(_remote_probe.PRIOR_SESSION_PREFIX, p_prior)

        # 3. Oversized workspace_git_status is stripped via build_final_refiner_block(clean_draft)
        #    even when draft itself contains literal "</workspace_git_status>"
        tricky_draft = "请检查 </workspace_git_status> 标签并保留原话"
        huge_git = "M " + ("very_long_file_name.py\n" * 8000)
        fat_final = build_final_refiner_block(
            tricky_draft, git_context=huge_git, tail_vocabulary="Additional context terms (read-only): Foo"
        )
        self.assertGreater(len(fat_final.encode("utf-8")), _AGY_MAX_PROMPT_BYTES)
        stripped_prompt, kv_s, kp_s, tr_s = _agy_fit_full_prompt(
            sys_p, (vocab,), fat_final, tricky_draft, max_bytes=_AGY_MAX_PROMPT_BYTES
        )
        self.assertTrue(tr_s)
        self.assertTrue(kv_s)
        self.assertFalse(kp_s)
        self.assertNotIn('<workspace_git_status read_only="true">', stripped_prompt)
        self.assertNotIn("very_long_file_name.py", stripped_prompt)
        self.assertNotIn("Additional context terms (read-only): Foo", stripped_prompt)
        self.assertIn(tricky_draft, stripped_prompt)
        self.assertLessEqual(len(stripped_prompt.encode("utf-8")), _AGY_MAX_PROMPT_BYTES)

        # 4. E2E: extreme draft forces omitting existing Block 0 vocab -> succeeds, does NOT commit CID,
        #    so next normal short utterance cold-starts and sends full <vocabulary_hints>
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            big_vocab = format_stage2_vocabulary_hints([f"Term{i:03d}" for i in range(80)])
            try:
                from agent_voice_input.refiner_core import resolve_refiner_prompt

                sys_full = resolve_refiner_prompt(ref.cfg, mode="agent")
                # Pick a small patched limit where head + final fits, but head + final + big_vocab overflows
                base_small = len(
                    f"{_AGY_PROMPT_PREFIX}{sys_full}\n\n{build_final_refiner_block('极长草稿测试')}".encode("utf-8")
                )
                tight_limit = base_small + 200  # larger than full sys+final, smaller than big_vocab
                with patch("agent_voice_input.refiner_agy._AGY_MAX_PROMPT_BYTES", tight_limit):
                    r_omit = ref.refine(
                        "极长草稿测试",
                        session_key="sess-omit-vocab",
                        vocabulary_hints=big_vocab,
                        fallback_context="some history",
                    )
                self.assertEqual(r_omit.used_fallback, "")
                self.assertEqual(r_omit.warning, "")
                # CID MUST NOT be committed when existing vocab was omitted
                st_omit = ref._threads[("sess-omit-vocab", "agent")]
                self.assertEqual(st_omit.conversation_id, "")
                self.assertEqual(st_omit.sent_blocks, ())

                # Next normal short utterance under full 175KB budget cold-starts with full vocab
                r_next = ref.refine(
                    "恢复正常短句",
                    session_key="sess-omit-vocab",
                    vocabulary_hints=big_vocab,
                    fallback_context="some history",
                )
                self.assertEqual(r_next.used_fallback, "")
                self.assertTrue(ref._threads[("sess-omit-vocab", "agent")].conversation_id)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e["event"] == "rpc"]
            prompts_sent = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            new_calls = [e for e in rpcs if e["method"] == "session/new"]
            self.assertEqual(len(new_calls), 2)
            self.assertNotIn('<vocabulary_hints read_only="true">', prompts_sent[0])
            self.assertNotIn("Term000", prompts_sent[0])
            self.assertIn('<vocabulary_hints read_only="true">', prompts_sent[1])
            self.assertIn("Term000", prompts_sent[1])

        # 5. E2E: draft itself exceeds 175KB even after stripping workspace -> payload_too_large,
        #    0 retries, 0 ACP spawns/prompts, fallback to asr_draft, pre-existing thread_state preserved
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                # Seed an existing valid thread_state first
                r_seed = ref.refine("正常第一句", session_key="sess-huge-draft", fallback_context="seed ctx")
                self.assertEqual(r_seed.used_fallback, "")
                seed_cid = ref._threads[("sess-huge-draft", "agent")].conversation_id
                self.assertTrue(seed_cid)
                prompts_before = len(
                    [e for e in _read_jsonl(log_file) if e["event"] == "rpc" and e["method"] == "session/prompt"]
                )

                huge_draft = "超长草稿" * 16_000  # 192,000 UTF-8 bytes > 175,000
                r_huge = ref.refine(
                    huge_draft,
                    session_key="sess-huge-draft",
                    fallback_context="seed ctx",
                )
                self.assertEqual(r_huge.used_fallback, "asr_draft")
                self.assertEqual(r_huge.retries, 0)
                self.assertFalse(r_huge.used_prior_session)
                self.assertIn("payload_too_large", r_huge.warning)
                self.assertEqual(r_huge.text, huge_draft)
                # Pre-existing thread_state untouched because ACP was never called
                self.assertEqual(ref._threads[("sess-huge-draft", "agent")].conversation_id, seed_cid)
                prompts_after = len(
                    [e for e in _read_jsonl(log_file) if e["event"] == "rpc" and e["method"] == "session/prompt"]
                )
                self.assertEqual(prompts_after, prompts_before)
            finally:
                ref.close()

    def test_prompt_budget_e2e_watermark_hot_overflow_fallback_retry_and_entry_guard(self) -> None:
        from agent_voice_input.hotwords_budget import format_stage2_vocabulary_hints

        class _MultiChunkTracker:
            has_bound_session = True

            def __init__(self, prior: str = "", chunks: list[str] | None = None) -> None:
                self.prior = prior
                self.chunks = list(chunks or [])

            def get_refiner_context_with_prior(
                self, session_key: str, **_kw: object
            ) -> tuple[str, list[str], str]:
                del session_key
                return self.prior, list(self.chunks), ""

            def get_state(self, session_key: str) -> object:
                del session_key
                return object()

        vocab = format_stage2_vocabulary_hints(["KestrelDB", "Ghostty"])

        # 1. Real 175KB+ 4-turn flow: cold trim (prior dropped -> used_prior_session=False) ->
        #    hot resume on logical watermark (no rebuild, warning=="") -> rolling eviction clean rebuild -> hot resume again
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            # Each CJK chunk ~96 KB UTF-8; prior ~30 KB -> total ~320 KB > 175 KB
            prior_txt = "[Speaker]\nPRIOR_MARKER_" + ("旧" * 10_000)
            c1 = "[Speaker]\nCHUNK1_OLD_" + ("一" * 32_000)
            c2 = "[Speaker]\nCHUNK2_MID_" + ("二" * 32_000) + "\n\n[CLI Agent]\nCHUNK2_TAIL_SENTINEL"
            c3 = "[Speaker]\nCHUNK3_NEW_" + ("三" * 24_000) + "\n\n[CLI Agent]\nCHUNK3_END"
            tracker = _MultiChunkTracker(prior=prior_txt, chunks=[c1, c2, c3])
            try:
                # Turn 1: cold start trims >320KB down to <=175KB, drops prior & c1, head-cuts c2, keeps vocab & c3
                r1 = ref.refine(
                    "第一句哨兵",
                    session_key="sess-real-175k",
                    tracker=tracker,  # type: ignore[arg-type]
                    vocabulary_hints=vocab,
                )
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.warning, "")
                self.assertFalse(r1.used_prior_session)
                st = ref._threads[("sess-real-175k", "agent")]
                cid1 = st.conversation_id
                self.assertTrue(cid1)
                self.assertEqual(st.turn_count, 1)
                self.assertFalse(st.has_prior)
                # Logical watermark MUST store all 5 original untrimmed blocks: [vocab, prior, c1, c2, c3]
                self.assertEqual(len(st.sent_blocks), 5)

                # Turn 2: append to c3 + open c4 -> MUST hot-resume cid1 without rebuild!
                c3_ext = c3 + "\n\n[Speaker]\nTURN2_APPEND_DELTA"
                c4 = "[Speaker]\nCHUNK4_BRAND_NEW"
                tracker.chunks = [c1, c2, c3_ext, c4]
                r2 = ref.refine(
                    "第二句热续聊",
                    session_key="sess-real-175k",
                    tracker=tracker,  # type: ignore[arg-type]
                    vocabulary_hints=vocab,
                )
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.warning, "")
                self.assertFalse(r2.used_prior_session)
                self.assertEqual(st.conversation_id, cid1)
                self.assertEqual(st.turn_count, 2)

                # Turn 3: rolling window evicts prior & c1 -> clean single cold rebuild
                tracker.prior = ""
                tracker.chunks = [c2, c3_ext, c4]
                r3 = ref.refine(
                    "第三句滑窗淘汰",
                    session_key="sess-real-175k",
                    tracker=tracker,  # type: ignore[arg-type]
                    vocabulary_hints=vocab,
                )
                self.assertEqual(r3.used_fallback, "")
                cid2 = st.conversation_id
                self.assertNotEqual(cid2, cid1)
                self.assertEqual(st.turn_count, 1)

                # Turn 4: c4 appends -> resumes cid2 immediately
                tracker.chunks = [c2, c3_ext, c4 + "\n\n[CLI Agent]\nTURN4_APPEND"]
                r4 = ref.refine(
                    "第四句恢复续聊",
                    session_key="sess-real-175k",
                    tracker=tracker,  # type: ignore[arg-type]
                    vocabulary_hints=vocab,
                )
                self.assertEqual(r4.used_fallback, "")
                self.assertEqual(st.conversation_id, cid2)
                self.assertEqual(st.turn_count, 2)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e["event"] == "rpc"]
            prompts_sent = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            new_calls = [e for e in rpcs if e["method"] == "session/new"]
            self.assertEqual(len(new_calls), 2)  # Turn 1 and Turn 3 only
            self.assertEqual(len(prompts_sent), 4)
            for p_txt in prompts_sent:
                self.assertLessEqual(len(p_txt.encode("utf-8")), _AGY_MAX_PROMPT_BYTES)
            self.assertIn("KestrelDB", prompts_sent[0])
            self.assertIn("CHUNK3_END", prompts_sent[0])
            self.assertIn("CHUNK2_TAIL_SENTINEL", prompts_sent[0])
            self.assertNotIn("PRIOR_MARKER_", prompts_sent[0])
            self.assertNotIn("CHUNK1_OLD_", prompts_sent[0])
            self.assertIn("TURN2_APPEND_DELTA", prompts_sent[1])
            self.assertIn("CHUNK4_BRAND_NEW", prompts_sent[1])
            self.assertNotIn("CHUNK1_OLD_", prompts_sent[1])
            self.assertNotIn("CHUNK3_NEW_", prompts_sent[1])

        # 2. Hot-turn delta overflow (>175KB) -> never sends partial delta to old CID;
        #    rebuilds cold session in-place (retries==0, turn_count==1) & updates has_prior accurately
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            tracker = _MultiChunkTracker(
                prior="[Speaker]\nSMALL_PRIOR_KEPT",
                chunks=["[Speaker]\n短初始块"],
            )
            try:
                # Turn 1: prior fits -> used_prior_session=True
                r1 = ref.refine(
                    "初始句",
                    session_key="sess-hot-overflow",
                    tracker=tracker,  # type: ignore[arg-type]
                )
                self.assertEqual(r1.used_fallback, "")
                self.assertTrue(r1.used_prior_session)
                st = ref._threads[("sess-hot-overflow", "agent")]
                cid1 = st.conversation_id
                self.assertTrue(st.has_prior)

                # Turn 2: small normal append -> hot resume inherits used_prior_session=True
                tracker.chunks = ["[Speaker]\n短初始块\n\n[CLI Agent]\n短回复"]
                r2 = ref.refine(
                    "热续聊继承prior",
                    session_key="sess-hot-overflow",
                    tracker=tracker,  # type: ignore[arg-type]
                )
                self.assertEqual(r2.used_fallback, "")
                self.assertTrue(r2.used_prior_session)
                self.assertEqual(st.conversation_id, cid1)
                self.assertEqual(st.turn_count, 2)

                # Turn 3: huge >190KB delta appended -> triggers cold rebuild in same attempt (retries==0),
                # prior is evicted by budget so used_prior_session becomes False
                huge_new_chunk = "[Speaker]\n" + ("巨量增量日志" * 12_000) + "\n\n[CLI Agent]\nHUGE_DELTA_TAIL"
                tracker.chunks.append(huge_new_chunk)
                r3 = ref.refine(
                    "超大增量转冷轮",
                    session_key="sess-hot-overflow",
                    tracker=tracker,  # type: ignore[arg-type]
                )
                self.assertEqual(r3.used_fallback, "")
                self.assertEqual(r3.retries, 0)
                self.assertFalse(r3.used_prior_session)
                cid2 = st.conversation_id
                self.assertNotEqual(cid2, cid1)
                self.assertEqual(st.turn_count, 1)
                self.assertFalse(st.has_prior)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e["event"] == "rpc"]
            prompt_rpcs = [e for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(prompt_rpcs), 3)
            # Turn 3 MUST NOT have sent any prompt to cid1
            self.assertEqual(prompt_rpcs[2]["params"]["sessionId"], cid2)
            p3 = prompt_rpcs[2]["params"]["prompt"][0]["text"]
            self.assertLessEqual(len(p3.encode("utf-8")), _AGY_MAX_PROMPT_BYTES)
            self.assertIn("HUGE_DELTA_TAIL", p3)

        # 3. Hot turn succeeds when prefix+final fits even if cold head+final would exceed limit;
        #    if resume expires (conversation error), cold fallback fails cleanly with payload_too_large
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="resume_expired")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=1, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("种子句", session_key="sess-hot-vs-cold", fallback_context="seed")
                self.assertEqual(r1.used_fallback, "")
                # Choose a draft whose hot_min fits under patched limit while sys_prompt + final overflows
                medium_draft = "d" * 2000
                hot_min_len = len(
                    f"{_AGY_PROMPT_PREFIX}{build_final_refiner_block(medium_draft, inline_commands=True)}".encode(
                        "utf-8"
                    )
                )
                tight_hot_only_limit = hot_min_len + 100  # much smaller than sys_prompt (~4KB+) + final
                with patch("agent_voice_input.refiner_agy._AGY_MAX_PROMPT_BYTES", tight_hot_only_limit):
                    # Live worker already holds cid -> hot turn succeeds without building cold prompt!
                    r2 = ref.refine(medium_draft, session_key="sess-hot-vs-cold", fallback_context="seed")
                    self.assertEqual(r2.used_fallback, "")
                    # Hot turn with oversized tail_vocabulary strips workspace_git_status and still succeeds on same cid
                    r2b = ref.refine(
                        medium_draft,
                        session_key="sess-hot-vs-cold",
                        fallback_context="seed",
                        tail_vocabulary="Additional context terms (read-only): " + ("LongTerm " * 80),
                    )
                    self.assertEqual(r2b.used_fallback, "")
                    # Simulate loaded_sessions eviction so next turn hits resume_expired -> cold fallback -> payload_too_large
                    assert ref._worker is not None
                    ref._worker.loaded_sessions.clear()
                    r3 = ref.refine(medium_draft, session_key="sess-hot-vs-cold", fallback_context="seed")
                    self.assertEqual(r3.used_fallback, "asr_draft")
                    self.assertEqual(r3.retries, 0)
                    self.assertIn("payload_too_large", r3.warning)
                    # Confirmed-expired CID MUST be cleared even when cold fallback hits payload_too_large
                    self.assertEqual(ref._threads[("sess-hot-vs-cold", "agent")].conversation_id, "")
            finally:
                ref.close()

        # 4. Both resume_expired fallback and exit_fail_first transient retry stay <= 175KB
        for scen in ("resume_expired", "exit_fail_first"):
            with tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario=scen)
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", max_retries=1, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                huge_fb = "[Speaker]\n" + ("回退重试长上下文" * 10_000) + "\n\n[CLI Agent]\nGUARD_TAIL_OK"
                try:
                    if scen == "resume_expired":
                        r_a = ref.refine("首句", session_key="sess-exp-guard", fallback_context=huge_fb)
                        self.assertEqual(r_a.used_fallback, "")
                        assert ref._worker is not None
                        ref._worker.loaded_sessions.clear()
                        r_b = ref.refine("过期回退句", session_key="sess-exp-guard", fallback_context=huge_fb)
                        self.assertEqual(r_b.used_fallback, "")
                    else:
                        r_retry = ref.refine("瞬态重试句", session_key="sess-retry-guard", fallback_context=huge_fb)
                        self.assertEqual(r_retry.used_fallback, "")
                        self.assertEqual(r_retry.retries, 1)
                finally:
                    ref.close()
                rpcs = [e for e in _read_jsonl(log_file) if e["event"] == "rpc" and e["method"] == "session/prompt"]
                self.assertGreaterEqual(len(rpcs), 1)
                for ev in rpcs:
                    txt = ev["params"]["prompt"][0]["text"]
                    self.assertLessEqual(len(txt.encode("utf-8")), _AGY_MAX_PROMPT_BYTES)
                    self.assertIn("GUARD_TAIL_OK", txt)

        # 5. Defense-in-depth in _run_acp_session: rejects >175KB prompt_text before spawning worker
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(Config(refiner=RefinerConfig(provider="agy")), env=env, runtime_dir=rt_dir)
            try:
                workdir = ref._ensure_agent_workdir()
                with self.assertRaises(_AgyRpcError) as cm_guard:
                    ref._run_acp_session(
                        agy_bin=env["AGY_BIN"],
                        workdir=workdir,
                        timeout_sec=5.0,
                        prompt_text="a" * (_AGY_MAX_PROMPT_BYTES + 1),
                    )
                self.assertEqual(cm_guard.exception.source, "payload_too_large")
                self.assertEqual(len(ref._active_procs), 0)
                self.assertEqual(_read_jsonl(log_file), [])
                # prompt_text=None (probe_ping) still works normally
                st_ping, _, _ = ref.probe_ping()
                self.assertEqual(st_ping, "OK")
            finally:
                ref.close()

    def test_pre_dispatch_init_error_preserves_cid_and_local_reject_keeps_shared_worker(self) -> None:
        # 1. P1: transient initialize failure after idle eviction (Phase 1 cold-clean clears CID)
        #    cleanly retries on spawn 3 with cold session/new; pre-dispatch local payload_too_large
        #    after cold-clean rejects without touching ACP.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="init_fail_on_call2")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=1, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("初始短句", session_key="sess-p1-cold", fallback_context="seed ctx")
                self.assertEqual(r1.used_fallback, "")
                st = ref._threads[("sess-p1-cold", "agent")]
                cid1 = st.conversation_id
                self.assertTrue(cid1)
                # Idle worker eviction triggers Phase 1 cold cleanup & clears cid1
                self.assertEqual(ref.evict_connections(), 1)
                self.assertEqual(st.conversation_id, "")

                # Spawn 2 fails initialize (transient), retry on spawn 3 succeeds cleanly via cold session/new
                r2 = ref.refine("冷清理后重试成功", session_key="sess-p1-cold", fallback_context="seed ctx")
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.retries, 1)
                self.assertTrue(st.conversation_id)
                self.assertNotEqual(st.conversation_id, cid1)
                self.assertEqual(st.turn_count, 1)
                self.assertIn("冷清理后重试成功", r2.text)

                # While live worker holds the session, a 173K-byte draft still fits hot (not cold)
                cid2 = st.conversation_id
                draft_173k = "a" * 173_000
                r3 = ref.refine(draft_173k, session_key="sess-p1-cold", fallback_context="seed ctx")
                self.assertEqual(r3.used_fallback, "")
                self.assertEqual(st.conversation_id, cid2)
                self.assertEqual(st.turn_count, 2)
                self.assertIn(draft_173k, r3.text)
            finally:
                ref.close()

            events = _read_jsonl(log_file)
            spawns = [e for e in events if e["event"] == "spawn"]
            # spawn 1 (Turn 1), spawn 2 (Turn 2 attempt 1 init fail), spawn 3 (Turn 2 retry cold ok + Turn 3 hot)
            self.assertEqual(len(spawns), 3)
            call3_rpcs = [e for e in events if e["event"] == "rpc" and e["call_idx"] == 3]
            self.assertIn("session/new", [e["method"] for e in call3_rpcs])
            self.assertNotIn("session/resume", [e["method"] for e in call3_rpcs])

        # 2. P2-1: pure-local payload_too_large (hot required, hot delta->cold, cold eviction)
        #    MUST keep healthy shared worker alive so other sessions & next turn stay hot (zero respawn/resume)
        class _MutableTracker:
            has_bound_session = True

            def __init__(self) -> None:
                self.chunks: dict[str, list[str]] = {}

            def get_refiner_context_with_prior(self, session_key: str, **_kw: object) -> tuple[str, list[str], str]:
                return "", list(self.chunks.get(session_key, [])), ""

            def get_state(self, session_key: str) -> object:
                return object() if session_key in self.chunks else None

        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            tracker = _MutableTracker()
            tracker.chunks["sess-shared-A"] = ["[Speaker]\n块A1"]
            tracker.chunks["sess-shared-B"] = ["[Speaker]\n块B1"]
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=1, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                ra1 = ref.refine("A首句", session_key="sess-shared-A", tracker=tracker)  # type: ignore[arg-type]
                rb1 = ref.refine("B首句", session_key="sess-shared-B", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual((ra1.used_fallback, rb1.used_fallback), ("", ""))
                worker_before = ref._worker
                self.assertIsNotNone(worker_before)
                pid_before = worker_before.proc.pid  # type: ignore[union-attr]
                cid_a = ref._threads[("sess-shared-A", "agent")].conversation_id
                cid_b = ref._threads[("sess-shared-B", "agent")].conversation_id
                rpcs_before = len([e for e in _read_jsonl(log_file) if e["event"] == "rpc"])

                # Case A: hot-turn required payload > 175KB
                huge_draft = "x" * 180_000
                ra_hot = ref.refine(huge_draft, session_key="sess-shared-A", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(ra_hot.used_fallback, "asr_draft")
                self.assertIn("payload_too_large", ra_hot.warning)
                self.assertIs(ref._worker, worker_before)
                self.assertEqual(ref._threads[("sess-shared-A", "agent")].conversation_id, cid_a)

                # Case B: hot delta overflows -> cold turn required payload also overflows
                tracker.chunks["sess-shared-A"] = ["[Speaker]\n块A1", "[Speaker]\n" + ("增量" * 100_000)]
                ra_delta = ref.refine("a" * 173_000, session_key="sess-shared-A", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(ra_delta.used_fallback, "asr_draft")
                self.assertIn("payload_too_large", ra_delta.warning)
                self.assertIs(ref._worker, worker_before)
                self.assertEqual(ref._threads[("sess-shared-A", "agent")].conversation_id, cid_a)

                # Case C: rolling eviction -> cold turn required payload overflows
                tracker.chunks["sess-shared-A"] = ["[Speaker]\n完全替换的新块"]
                ra_evict = ref.refine("a" * 173_000, session_key="sess-shared-A", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(ra_evict.used_fallback, "asr_draft")
                self.assertIn("payload_too_large", ra_evict.warning)
                self.assertIs(ref._worker, worker_before)

                # Zero ACP RPCs occurred during all three local rejections
                self.assertEqual(len([e for e in _read_jsonl(log_file) if e["event"] == "rpc"]), rpcs_before)

                # Follow-up normal turns on sess-shared-B and sess-shared-A both stay hot on exact same worker PID!
                tracker.chunks["sess-shared-A"] = ["[Speaker]\n块A1"]
                rb2 = ref.refine("B第二句", session_key="sess-shared-B", tracker=tracker)  # type: ignore[arg-type]
                ra2 = ref.refine("A第二句", session_key="sess-shared-A", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual((rb2.used_fallback, ra2.used_fallback), ("", ""))
                self.assertIs(ref._worker, worker_before)
                self.assertEqual(ref._worker.proc.pid, pid_before)  # type: ignore[union-attr]
                self.assertEqual(ref._threads[("sess-shared-B", "agent")].conversation_id, cid_b)
                self.assertEqual(ref._threads[("sess-shared-A", "agent")].conversation_id, cid_a)
            finally:
                ref.close()

            events = _read_jsonl(log_file)
            self.assertEqual(len([e for e in events if e["event"] == "spawn"]), 1)
            post_rpcs = [e["method"] for e in events if e["event"] == "rpc"][rpcs_before:]
            # Strictly two direct session/prompt calls (zero initialize, session/resume, or set_config_option)
            self.assertEqual(post_rpcs, ["session/prompt", "session/prompt"])

        # 3. R2 P1: first os.write on session/prompt fails with BrokenPipeError (0 bytes written)
        #    discards worker + cold-cleans isolated storage, then retry cleanly opens fresh session/new;
        #    partial write (>0 bytes) followed by BrokenPipeError clears CID on non-retry failure.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=1, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("种子一", session_key="sess-p1-write0", fallback_context="seed ctx")
                self.assertEqual(r1.used_fallback, "")
                st = ref._threads[("sess-p1-write0", "agent")]
                cid1 = st.conversation_id
                w1 = ref._worker
                self.assertIsNotNone(w1)
                target_fd = w1.stdin_fd  # type: ignore[union-attr]

                orig_write = os.write
                injected = [False]

                def _fail_first_write_zero_bytes(fd: int, buf: bytes | memoryview) -> int:
                    if fd == target_fd and not injected[0]:
                        injected[0] = True
                        w1.proc.terminate()  # type: ignore[union-attr]
                        raise BrokenPipeError("broken pipe before any byte written")
                    return orig_write(fd, buf)

                with patch("agent_voice_input.refiner_agy.os.write", side_effect=_fail_first_write_zero_bytes):
                    r2 = ref.refine("断管后冷恢复成功", session_key="sess-p1-write0", fallback_context="seed ctx")
                self.assertTrue(injected[0])
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.retries, 1)
                self.assertTrue(st.conversation_id)
                self.assertNotEqual(st.conversation_id, cid1)
                self.assertEqual(st.turn_count, 1)
            finally:
                ref.close()

            events = _read_jsonl(log_file)
            call2_rpcs = [e for e in events if e["event"] == "rpc" and e["call_idx"] == 2]
            self.assertIn("session/new", [e["method"] for e in call2_rpcs])
            self.assertNotIn("session/resume", [e["method"] for e in call2_rpcs])

        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("种子二", session_key="sess-p1-partial", fallback_context="seed ctx")
                self.assertEqual(r1.used_fallback, "")
                st = ref._threads[("sess-p1-partial", "agent")]
                self.assertTrue(st.conversation_id)
                w1 = ref._worker
                self.assertIsNotNone(w1)
                target_fd = w1.stdin_fd  # type: ignore[union-attr]

                orig_write = os.write
                writes_seen = [0]

                def _partial_write_then_pipe_err(fd: int, buf: bytes | memoryview) -> int:
                    if fd == target_fd:
                        writes_seen[0] += 1
                        if writes_seen[0] == 1:
                            # Write first 64 bytes -> positive write triggers on_prompt_dispatch!
                            return orig_write(fd, bytes(buf[:64]))
                        w1.proc.terminate()  # type: ignore[union-attr]
                        raise BrokenPipeError("broken pipe after partial prompt write")
                    return orig_write(fd, buf)

                with patch("agent_voice_input.refiner_agy.os.write", side_effect=_partial_write_then_pipe_err):
                    r2 = ref.refine("部分写出后断管", session_key="sess-p1-partial", fallback_context="seed ctx")
                self.assertGreaterEqual(writes_seen[0], 2)
                self.assertEqual(r2.used_fallback, "asr_draft")
                # Because positive bytes were written to session/prompt, CID MUST be cleared!
                self.assertEqual(st.conversation_id, "")
                self.assertEqual(st.turn_count, 0)
                self.assertEqual(st.sent_blocks, ())
            finally:
                ref.close()

        # 4. R2 P2: pure-local payload_too_large MUST NOT keep or re-arm an already-exited idle worker
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
                idle_ttl_sec=60.0,
            )
            try:
                r1 = ref.refine("种下空闲worker", session_key="sess-dead-w", fallback_context="seed")
                self.assertEqual(r1.used_fallback, "")
                st = ref._threads[("sess-dead-w", "agent")]
                cid1 = st.conversation_id
                dead_w = ref._worker
                self.assertIsNotNone(dead_w)
                # Kill the idle worker process externally so is_alive() becomes False while ref._worker still points to it
                dead_w.proc.terminate()  # type: ignore[union-attr]
                dead_w.proc.wait(timeout=2.0)  # type: ignore[union-attr]
                self.assertFalse(dead_w.is_alive())  # type: ignore[union-attr]

                r_rej = ref.refine("z" * 180_000, session_key="sess-dead-w", fallback_context="seed")
                self.assertEqual(r_rej.used_fallback, "asr_draft")
                self.assertIn("payload_too_large", r_rej.warning)
                # Dead worker MUST be reaped & cold-cleaned (not kept & re-armed)
                self.assertIsNone(ref._worker)
                self.assertIsNone(ref._idle_timer)
                self.assertEqual(st.conversation_id, "")
            finally:
                ref.close()

    def test_agy_prompt_includes_spoken_symbols_and_never_mounts_gpt_anti_compression(self) -> None:
        from agent_voice_input.config import GeneralHistoryConfig

        self.assertIn("点 harness -> .harness, 斜杠 compact -> /compact, --force", prompts.AGENT_MODE_GUIDANCE)
        self.assertNotIn(prompts.GPT_ANTI_COMPRESSION_ADDENDUM, prompts.REFINER_SYSTEM_PROMPT)
        self.assertNotIn(prompts.GPT_ANTI_COMPRESSION_ADDENDUM, prompts.REFINER_GENERAL_SYSTEM_PROMPT)

        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(
                    refiner=RefinerConfig(
                        provider="agy",
                        include_git_status=False,
                        general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                    )
                ),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r_agent = ref.refine("看下点 harness 配置", mode="agent", session_key="agy-scope-agent")
                self.assertEqual(r_agent.used_fallback, "")
                r_gen = ref.refine("晚上吃什么", mode="general")
                self.assertEqual(r_gen.used_fallback, "")
                r_gen_hist = ref.refine(
                    "还是吃火锅吧",
                    mode="general",
                    general_history=("[12-16 18:00 Notes] 晚上吃什么",),
                )
                self.assertEqual(r_gen_hist.used_fallback, "")
            finally:
                ref.close()

            prompt_calls = [
                e["params"]["prompt"][0]["text"]
                for e in _read_jsonl(log_file)
                if e.get("event") == "rpc" and e.get("method") == "session/prompt"
            ]
            self.assertEqual(len(prompt_calls), 3)
            p_agent, p_gen, p_gen_hist = prompt_calls
            self.assertIn("点 harness -> .harness, 斜杠 compact -> /compact, --force", p_agent)
            self.assertNotIn(prompts.GPT_ANTI_COMPRESSION_ADDENDUM, p_agent)
            self.assertNotIn("Long-monologue fidelity", p_agent)
            self.assertNotIn(prompts.GPT_ANTI_COMPRESSION_ADDENDUM, p_gen)
            self.assertNotIn("点 harness -> .harness", p_gen)
            self.assertIn("<personal_dictation_log>", p_gen_hist)
            self.assertNotIn(prompts.GPT_ANTI_COMPRESSION_ADDENDUM, p_gen_hist)

    def test_agy_system_prompt_append_helpers_and_echo_markers(self) -> None:
        # 1. Echo markers & _is_protocol_block_echo coverage for AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER
        self.assertIn(
            "edit only the dictated draft inside",
            prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER.lower(),
        )
        self.assertIn(
            "zero deliberation: do not spend internal reasoning",
            prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER.lower(),
        )
        self.assertTrue(_is_protocol_block_echo(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER, "普通草稿"))
        self.assertNotEqual(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER, prompts.REFINER_TASK_REMINDER)

        # 2. Capability parser
        self.assertTrue(
            _agy_supports_system_prompt_append(
                {"agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": True}}}}}
            )
        )
        for non_cap in (
            {},
            {"agentCapabilities": None},
            {"agentCapabilities": {"_meta": None}},
            {"agentCapabilities": {"_meta": {"antigravity": None}}},
            {"agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": False}}}}},
            {"agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": "true"}}}}},
            {"agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": 1}}}}},
        ):
            self.assertFalse(_agy_supports_system_prompt_append(non_cap))

        # 3. Gate B boundaries
        self.assertFalse(_agy_should_use_fidelity_reminder("agent", "a" * 299, 90_000))
        self.assertFalse(_agy_should_use_fidelity_reminder("agent", "a" * 300, 29_999))
        self.assertTrue(_agy_should_use_fidelity_reminder("agent", "a" * 300, 30_000))
        self.assertFalse(_agy_should_use_fidelity_reminder("agent", "a" * 399, 29_999))
        self.assertTrue(_agy_should_use_fidelity_reminder("agent", "a" * 400, 0))
        self.assertFalse(_agy_should_use_fidelity_reminder("general", "a" * 500, 50_000))

        # 4. Reminder replacement & budget degradation candidates preserve fingerprints
        plain = "no reminder tail"
        self.assertEqual(
            _agy_replace_task_reminder(plain, prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER),
            plain,
        )
        fb = build_final_refiner_block(
            "a" * 420,
            git_context="M src/refiner_agy.py",
            recalled_vocabulary="Antigravity, py_zerokit",
        )
        cands = _agy_final_block_candidates(
            fb,
            "a" * 420,
            recalled_vocabulary="Antigravity, py_zerokit",
            task_reminder=prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER,
        )
        self.assertEqual(len(cands), 3)
        for cand in cands:
            self.assertTrue(cand.endswith(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER))
            self.assertNotIn(prompts.REFINER_TASK_REMINDER, cand)
            self.assertTrue(_is_protocol_block_echo(cand, "普通草稿"))

        # _agy_fit_full_prompt respects task_reminder on both intact and degraded candidates
        prompt_intact, _, _, trimmed_intact = _agy_fit_full_prompt(
            "SYS",
            [],
            fb,
            "a" * 420,
            max_bytes=10_000,
            recalled_vocabulary="Antigravity, py_zerokit",
            task_reminder=prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER,
        )
        self.assertFalse(trimmed_intact)
        self.assertTrue(prompt_intact.endswith(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER))

        tight_limit = len(f"{_AGY_PROMPT_PREFIX}SYS\n\n{cands[1]}".encode("utf-8")) + 10
        prompt_deg, _, _, trimmed_deg = _agy_fit_full_prompt(
            "SYS",
            [],
            fb,
            "a" * 420,
            max_bytes=tight_limit,
            recalled_vocabulary="Antigravity, py_zerokit",
            task_reminder=prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER,
        )
        self.assertTrue(trimmed_deg)
        self.assertNotIn('<workspace_git_status read_only="true">', prompt_deg)
        self.assertIn('<vocabulary_hints read_only="true">', prompt_deg)
        self.assertTrue(prompt_deg.endswith(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER))

    def test_agy_system_prompt_append_agent_lifecycle_prewarm_and_eviction(self) -> None:
        class _GrowTracker:
            has_bound_session = True

            def __init__(self) -> None:
                self.chunks: list[str] = ["[Speaker]\n初始会话上下文"]

            def get_refiner_context_with_prior(self, session_key: str, **_kw: object) -> tuple[str, list[str], str]:
                return "", list(self.chunks), ""

            def get_state(self, session_key: str) -> object:
                return object()

        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_SYS_PROMPT_APPEND"] = "1"
            cfg = Config(refiner=RefinerConfig(provider="agy", include_git_status=False))
            self.assertEqual(cfg.refiner.session_max_turns, 0)
            ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
            tracker = _GrowTracker()
            try:
                # Prewarm populates supports_system_prompt_append on the live worker
                ref.prepare_session("sess-sys")
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    with ref._state_lock:
                        if ref._worker is not None and not ref._worker_busy:
                            break
                    time.sleep(0.01)
                self.assertIsNotNone(ref._worker)
                self.assertTrue(ref._worker.supports_system_prompt_append)  # type: ignore[union-attr]

                # Turn 1 (short draft <300c): session/new carries _meta.antigravity.systemPrompt.append;
                # user prompt omits duplicated sys_prompt and uses standard REFINER_TASK_REMINDER.
                r1 = ref.refine("短句第一轮", session_key="sess-sys", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r1.used_fallback, "")
                st = ref._threads[("sess-sys", "agent")]
                cid1 = st.conversation_id
                ph1 = st.prompt_hash
                self.assertTrue(st.system_prompt_appended)

                # Turn 2 (long draft >=400c): warm reuse of SAME cid1 & prompt_hash, switches to fidelity reminder
                long_draft = "长独白测试内容" * 60  # 420 chars
                r2 = ref.refine(long_draft, session_key="sess-sys", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(st.conversation_id, cid1)
                self.assertEqual(st.prompt_hash, ph1)
                self.assertEqual(st.turn_count, 2)

                # Turn 3 (short draft again): still reuses SAME cid1 & reverts to standard REFINER_TASK_REMINDER
                r3 = ref.refine("回到短句", session_key="sess-sys", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r3.used_fallback, "")
                self.assertEqual(st.conversation_id, cid1)
                self.assertEqual(st.turn_count, 3)

                # Turn 4 (mid draft = 300c + ctx_chars >= 30K via append-only delta): SAME cid1 + fidelity reminder
                tracker.chunks = ["[Speaker]\n初始会话上下文\n" + ("背景日志" * 8000)]
                mid_draft = "中长句" * 100  # 300 chars
                r4 = ref.refine(mid_draft, session_key="sess-sys", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r4.used_fallback, "")
                self.assertEqual(st.conversation_id, cid1)
                self.assertEqual(st.turn_count, 4)

                # Turn 5 after loaded_sessions eviction on live worker: resumes cid1 via session/resume and keeps fidelity reminder
                assert ref._worker is not None
                ref._worker.loaded_sessions.clear()
                r5 = ref.refine(long_draft, session_key="sess-sys", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r5.used_fallback, "")
                self.assertEqual(st.conversation_id, cid1)
                self.assertEqual(st.turn_count, 5)

                # Turn 6 (fresh cold session starting directly with long draft):
                # Turn 1 itself gets both _meta.antigravity.systemPrompt.append AND fidelity reminder.
                r6 = ref.refine(long_draft, session_key="sess-cold-long", fallback_context="cold ctx")
                self.assertEqual(r6.used_fallback, "")

                # Turn 7 (changed extra_instructions -> prompt_hash changes -> isolates in fresh session/new)
                ref.cfg = Config(
                    refiner=RefinerConfig(
                        provider="agy",
                        include_git_status=False,
                        extra_instructions=("Always keep acronyms uppercase",),
                    )
                )
                r7 = ref.refine("改提示词后第一句", session_key="sess-sys", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r7.used_fallback, "")
                self.assertNotEqual(st.conversation_id, cid1)
                self.assertNotEqual(st.prompt_hash, ph1)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            new_calls = [e for e in rpcs if e["method"] == "session/new"]
            resume_calls = [e for e in rpcs if e["method"] == "session/resume"]
            prompt_calls = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            # Exactly 3 session/new: Turn 1 (sess-sys), Turn 6 (sess-cold-long), Turn 7 (extra_instructions changed)
            self.assertEqual(len(new_calls), 3)
            self.assertEqual(len(resume_calls), 1)
            for nc in new_calls:
                sp_meta = nc["params"].get("_meta", {}).get("antigravity", {}).get("systemPrompt", {})
                self.assertIn(prompts.REFINER_SYSTEM_PROMPT, sp_meta.get("append", ""))
            self.assertIn(
                "Always keep acronyms uppercase",
                new_calls[2]["params"]["_meta"]["antigravity"]["systemPrompt"]["append"],
            )

            self.assertEqual(len(prompt_calls), 7)
            for idx, p_txt in enumerate(prompt_calls):
                self.assertTrue(p_txt.startswith(_AGY_PROMPT_PREFIX))
                self.assertNotIn(prompts.REFINER_SYSTEM_PROMPT, p_txt)
                if idx in (1, 3, 4, 5):
                    self.assertTrue(p_txt.endswith(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE))
                    self.assertNotIn(prompts.REFINER_TASK_REMINDER_INLINE, p_txt)
                    self.assertNotIn(prompts.REFINER_TASK_REMINDER, p_txt)
                else:
                    self.assertTrue(p_txt.endswith(prompts.REFINER_TASK_REMINDER_INLINE))
                    self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE, p_txt)
                    self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER, p_txt)

    def test_agy_legacy_fallback_and_general_mode_system_prompt_append(self) -> None:
        from agent_voice_input.config import GeneralHistoryConfig

        long_draft = "长草稿回退验证" * 60  # 420 chars (>= Gate B 400)
        large_gh_chunk = "[12-17 10:00 Notes] " + ("个人历史上下文" * 5000)  # >= 30K chars

        # 1. Legacy agy (no systemPrompt.append capability): BOTH agent and general modes
        #    fall back to inline sys_prompt, no _meta, and NEVER activate Gate B fidelity reminder.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            # AGY_TEST_SYS_PROMPT_APPEND unset -> legacy initialize response
            ref = AgyRefiner(
                Config(
                    refiner=RefinerConfig(
                        provider="agy",
                        include_git_status=False,
                        general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                    )
                ),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine(long_draft, session_key="sess-legacy", fallback_context="ctx " * 8000)
                self.assertEqual(r1.used_fallback, "")
                st = ref._threads[("sess-legacy", "agent")]
                cid1 = st.conversation_id
                self.assertFalse(st.system_prompt_appended)

                r2 = ref.refine(long_draft, session_key="sess-legacy", fallback_context="ctx " * 8000)
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(st.conversation_id, cid1)

                rg_stateless = ref.refine(long_draft, mode="general")
                self.assertEqual(rg_stateless.used_fallback, "")

                rg_hist1 = ref.refine(
                    long_draft,
                    mode="general",
                    general_history=(large_gh_chunk,),
                )
                self.assertEqual(rg_hist1.used_fallback, "")
                st_gh = ref._threads[("avi-general:global", "general")]
                gh_cid1 = st_gh.conversation_id
                self.assertTrue(gh_cid1)
                self.assertFalse(st_gh.system_prompt_appended)

                rg_hist2 = ref.refine(
                    long_draft,
                    mode="general",
                    general_history=(large_gh_chunk + "\n\n[12-17 10:01 Notes] 第二条",),
                )
                self.assertEqual(rg_hist2.used_fallback, "")
                self.assertEqual(st_gh.conversation_id, gh_cid1)
                self.assertEqual(st_gh.turn_count, 2)
                self.assertFalse(st_gh.system_prompt_appended)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            new_calls = [e for e in rpcs if e["method"] == "session/new"]
            prompt_calls = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(new_calls), 3)
            for nc in new_calls:
                self.assertNotIn("_meta", nc["params"])
            self.assertEqual(len(prompt_calls), 5)
            self.assertIn(prompts.REFINER_SYSTEM_PROMPT, prompt_calls[0])
            self.assertIn(prompts.REFINER_GENERAL_SYSTEM_PROMPT, prompt_calls[2])
            self.assertIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, prompt_calls[3])
            for p_txt in prompt_calls:
                self.assertTrue(p_txt.startswith(_AGY_PROMPT_PREFIX))
                self.assertTrue(p_txt.endswith(prompts.REFINER_TASK_REMINDER_INLINE))
                self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE, p_txt)
                self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER, p_txt)
            legacy_stateless_prompt = prompt_calls[2]
            legacy_gh_cold_prompt = prompt_calls[3]
            legacy_gh_warm_prompt = prompt_calls[4]
            self.assertIn('<personal_dictation_log read_only="true">', legacy_gh_cold_prompt)
            self.assertIn(large_gh_chunk, legacy_gh_cold_prompt)
            self.assertIn("</personal_dictation_log>", legacy_gh_cold_prompt)
            self.assertIn("[12-17 10:01 Notes] 第二条", legacy_gh_warm_prompt)
            self.assertNotIn("[12-17 10:00 Notes]", legacy_gh_warm_prompt)

        # 2. Capable agy (systemPrompt.append=True) in BOTH stateless general and general_history:
        #    injects mode-specific sys_prompt into _meta.antigravity.systemPrompt.append,
        #    strips duplicated inline sys_prompt while keeping [avi-refiner]\n, and NEVER activates Gate B.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_SYS_PROMPT_APPEND"] = "1"
            ref = AgyRefiner(
                Config(
                    refiner=RefinerConfig(
                        provider="agy",
                        include_git_status=False,
                        general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                    )
                ),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                # 2a. Stateless general mode (no general_history attached) with long draft >= 400c
                rg_plain = ref.refine(long_draft, mode="general")
                self.assertEqual(rg_plain.used_fallback, "")
                self.assertNotIn(("avi-general:global", "general"), ref._threads)

                # 2b. general_history global thread: cold + warm turns with long draft & >= 30K ctx
                rg1 = ref.refine(
                    long_draft,
                    mode="general",
                    general_history=(large_gh_chunk,),
                )
                self.assertEqual(rg1.used_fallback, "")
                st_gh = ref._threads[("avi-general:global", "general")]
                gh_cid = st_gh.conversation_id
                self.assertTrue(gh_cid)
                self.assertTrue(st_gh.system_prompt_appended)
                self.assertEqual(st_gh.turn_count, 1)

                rg2 = ref.refine(
                    long_draft,
                    mode="general",
                    general_history=(large_gh_chunk + "\n\n[12-17 10:01 Notes] 第二条",),
                )
                self.assertEqual(rg2.used_fallback, "")
                self.assertEqual(st_gh.conversation_id, gh_cid)
                self.assertTrue(st_gh.system_prompt_appended)
                self.assertEqual(st_gh.turn_count, 2)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            new_calls = [e["params"] for e in rpcs if e["method"] == "session/new"]
            prompt_calls = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(new_calls), 2)
            self.assertEqual(len(prompt_calls), 3)

            plain_meta = new_calls[0].get("_meta", {}).get("antigravity", {}).get("systemPrompt", {})
            plain_sys = plain_meta.get("append", "")
            self.assertIn(prompts.REFINER_GENERAL_SYSTEM_PROMPT, plain_sys)
            self.assertNotIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, plain_sys)

            hist_meta = new_calls[1].get("_meta", {}).get("antigravity", {}).get("systemPrompt", {})
            hist_sys = hist_meta.get("append", "")
            self.assertIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, hist_sys)

            # Native append cold turns match legacy cold turns byte-for-byte after removing <sys_prompt>\n\n
            expected_plain_prefix = f"{_AGY_PROMPT_PREFIX}{plain_sys}\n\n"
            self.assertTrue(legacy_stateless_prompt.startswith(expected_plain_prefix))
            self.assertEqual(
                prompt_calls[0],
                f"{_AGY_PROMPT_PREFIX}{legacy_stateless_prompt[len(expected_plain_prefix):]}",
            )

            expected_hist_prefix = f"{_AGY_PROMPT_PREFIX}{hist_sys}\n\n"
            self.assertTrue(legacy_gh_cold_prompt.startswith(expected_hist_prefix))
            self.assertEqual(
                prompt_calls[1],
                f"{_AGY_PROMPT_PREFIX}{legacy_gh_cold_prompt[len(expected_hist_prefix):]}",
            )
            # Cold turn preserves the full personal history body after stripping system prompt
            self.assertIn('<personal_dictation_log read_only="true">', prompt_calls[1])
            self.assertIn(large_gh_chunk, prompt_calls[1])
            self.assertIn("</personal_dictation_log>", prompt_calls[1])

            # Warm turn sends only the incremental delta and never repeats turn-1 history
            self.assertIn('<personal_dictation_log read_only="true">', prompt_calls[2])
            self.assertIn("[12-17 10:01 Notes] 第二条", prompt_calls[2])
            self.assertNotIn("[12-17 10:00 Notes]", prompt_calls[2])
            self.assertNotIn(large_gh_chunk, prompt_calls[2])
            self.assertEqual(prompt_calls[2], legacy_gh_warm_prompt)

            for p_txt in prompt_calls:
                self.assertTrue(p_txt.startswith(_AGY_PROMPT_PREFIX))
                self.assertNotIn(prompts.REFINER_GENERAL_SYSTEM_PROMPT, p_txt)
                self.assertNotIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, p_txt)
                self.assertTrue(p_txt.endswith(prompts.REFINER_TASK_REMINDER_INLINE))
                self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE, p_txt)
                self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER, p_txt)

    def test_agy_fidelity_reminder_preserved_through_warm_and_cold_budget_degradation(self) -> None:
        class _DegradeTracker:
            has_bound_session = True

            def __init__(self) -> None:
                self.chunks: list[str] = ["[Speaker]\n种子块"]
                self.git_ctx: str = ""

            def get_refiner_context_with_prior(self, session_key: str, **_kw: object) -> tuple[str, list[str], str]:
                return "", list(self.chunks), self.git_ctx

            def get_state(self, session_key: str) -> object:
                return object()

        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_SYS_PROMPT_APPEND"] = "1"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=True)),
                env=env,
                runtime_dir=rt_dir,
            )
            tracker = _DegradeTracker()
            try:
                # Turn 1: cold seed session
                r1 = ref.refine("种子句", session_key="sess-deg", tracker=tracker)  # type: ignore[arg-type]
                self.assertEqual(r1.used_fallback, "")

                # Turn 2: warm delta + huge git_ctx exceeds 175KB -> degrades to recalled_only candidate
                # while keeping AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER
                tracker.chunks = ["[Speaker]\n种子块\n" + ("w" * 165_000)]
                tracker.git_ctx = "M " + ("g" * 12_000)
                r2 = ref.refine(
                    "d" * 500,
                    session_key="sess-deg",
                    tracker=tracker,  # type: ignore[arg-type]
                    recalled_vocabulary="Antigravity, py_zerokit",
                )
                self.assertEqual(r2.used_fallback, "")

                # Turn 3: fresh cold session whose huge git_ctx forces cold candidate degradation ->
                # strips sys_prompt via _meta and still swaps trailing reminder to fidelity reminder.
                tracker.chunks = ["[Speaker]\n种子块"]
                tracker.git_ctx = "M " + ("g" * 170_000)
                r3 = ref.refine(
                    "d" * 500,
                    session_key="sess-deg-cold",
                    tracker=tracker,  # type: ignore[arg-type]
                    recalled_vocabulary="Antigravity, py_zerokit",
                )
                self.assertEqual(r3.used_fallback, "")
            finally:
                ref.close()

            prompt_calls = [
                e["params"]["prompt"][0]["text"]
                for e in _read_jsonl(log_file)
                if e.get("event") == "rpc" and e.get("method") == "session/prompt"
            ]
            self.assertEqual(len(prompt_calls), 3)
            p_warm_deg, p_cold_deg = prompt_calls[1], prompt_calls[2]
            for p_deg in (p_warm_deg, p_cold_deg):
                self.assertLessEqual(len(p_deg.encode("utf-8")), _AGY_MAX_PROMPT_BYTES)
                self.assertNotIn('<workspace_git_status read_only="true">', p_deg)
                self.assertIn('<vocabulary_hints read_only="true">', p_deg)
                self.assertTrue(p_deg.endswith(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE))
                self.assertNotIn(prompts.REFINER_TASK_REMINDER_INLINE, p_deg)
                self.assertNotIn(prompts.REFINER_TASK_REMINDER, p_deg)
            self.assertNotIn(prompts.REFINER_SYSTEM_PROMPT, p_cold_deg)

    def test_agy_system_prompt_append_bidirectional_capability_switch_rebuilds_cold(self) -> None:
        long_draft = "能力切换长草稿验证" * 60  # 480 chars (>= Gate B 400)

        for direction, init_cap, next_cap in (
            ("downgrade", "1", "0"),
            ("upgrade", "0", "1"),
        ):
            for use_prewarm in (False, True):
                with tempfile.TemporaryDirectory() as td:
                    rt_dir, log_file, env = self._setup_fake_env(td)
                    env["AGY_TEST_SYS_PROMPT_APPEND"] = init_cap
                    ref = AgyRefiner(
                        Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                        env=env,
                        runtime_dir=rt_dir,
                    )
                    skey = f"sess-cap-{direction}-{'pw' if use_prewarm else 'direct'}"
                    try:
                        # Turn 1 establishes initial thread state under init_cap
                        r1 = ref.refine("第一轮短句", session_key=skey, fallback_context="ctx-switch")
                        self.assertEqual(r1.used_fallback, "")
                        st = ref._threads[(skey, "agent")]
                        cid1 = st.conversation_id
                        ph1 = st.prompt_hash
                        self.assertTrue(cid1)
                        self.assertEqual(st.system_prompt_appended, init_cap == "1")

                        # Restart worker with flipped capability (with or without prepare_session prewarm)
                        self.assertEqual(ref.evict_connections(), 1)
                        self.assertTrue(ref._wait_bg_stop_threads(timeout_sec=5.0, join_all=True))
                        env["AGY_TEST_SYS_PROMPT_APPEND"] = next_cap
                        prewarm_pid: int | None = None
                        if use_prewarm:
                            ref.prepare_session(skey)
                            dl = time.monotonic() + 5.0
                            while time.monotonic() < dl:
                                with ref._state_lock:
                                    if ref._worker is not None and not ref._worker_busy:
                                        break
                                time.sleep(0.01)
                            self.assertIsNotNone(ref._worker)
                            self.assertEqual(
                                ref._worker.supports_system_prompt_append,  # type: ignore[union-attr]
                                next_cap == "1",
                            )
                            prewarm_pid = ref._worker.proc.pid  # type: ignore[union-attr]

                        # Turn 2 MUST detect capability change, drop cid1 without session/resume,
                        # and cold-rebuild matching next_cap while keeping prompt_hash intact.
                        r2 = ref.refine(long_draft, session_key=skey, fallback_context="ctx-switch")
                        self.assertEqual(r2.used_fallback, "")
                        self.assertNotEqual(st.conversation_id, cid1)
                        self.assertEqual(st.prompt_hash, ph1)
                        self.assertEqual(st.turn_count, 1)
                        self.assertEqual(st.system_prompt_appended, next_cap == "1")
                        if prewarm_pid is not None:
                            self.assertEqual(ref._worker.proc.pid, prewarm_pid)  # type: ignore[union-attr]
                    finally:
                        ref.close()

                    events = _read_jsonl(log_file)
                    spawns = [e for e in events if e["event"] == "spawn"]
                    rpcs = [e for e in events if e["event"] == "rpc"]
                    resume_calls = [e for e in rpcs if e["method"] == "session/resume"]
                    new_calls = [e for e in rpcs if e["method"] == "session/new"]
                    prompt_calls = [
                        e["params"]["prompt"][0]["text"]
                        for e in rpcs
                        if e["method"] == "session/prompt"
                    ]

                    self.assertEqual(len(spawns), 2)
                    self.assertEqual(resume_calls, [])
                    self.assertEqual(len(new_calls), 2)
                    self.assertEqual(len(prompt_calls), 2)

                    p2 = prompt_calls[1]
                    self.assertTrue(p2.startswith(_AGY_PROMPT_PREFIX))
                    if next_cap == "0":
                        self.assertNotIn("_meta", new_calls[1]["params"])
                        self.assertIn(prompts.REFINER_SYSTEM_PROMPT, p2)
                        self.assertTrue(p2.endswith(prompts.REFINER_TASK_REMINDER_INLINE))
                        self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE, p2)
                    else:
                        sp_meta = (
                            new_calls[1]["params"].get("_meta", {}).get("antigravity", {}).get("systemPrompt", {})
                        )
                        self.assertIn(prompts.REFINER_SYSTEM_PROMPT, sp_meta.get("append", ""))
                        self.assertNotIn(prompts.REFINER_SYSTEM_PROMPT, p2)
                        self.assertTrue(p2.endswith(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE))
                        self.assertNotIn(prompts.REFINER_TASK_REMINDER_INLINE, p2)

    def test_agy_general_history_system_prompt_append_capability_switch_and_extra_instructions(self) -> None:
        from agent_voice_input.config import GeneralHistoryConfig

        long_draft = "通用全局线程能力切换长草稿" * 40  # 480 chars (>= Gate B 400)
        large_gh = ("[12-17 10:00 Notes] " + ("通用历史记录" * 5200),)  # >= 30K chars

        # 1. Bidirectional capability switch (1->0 and 0->1) on ("avi-general:global", "general")
        #    for both direct restart and prewarm paths
        rebuilt_p2_by_cap: dict[tuple[bool, str], str] = {}
        rebuilt_sys_append_by_prewarm: dict[bool, str] = {}
        for _direction, init_cap, next_cap in (
            ("downgrade", "1", "0"),
            ("upgrade", "0", "1"),
        ):
            for use_prewarm in (False, True):
                with tempfile.TemporaryDirectory() as td:
                    rt_dir, log_file, env = self._setup_fake_env(td)
                    env["AGY_TEST_SYS_PROMPT_APPEND"] = init_cap
                    ref = AgyRefiner(
                        Config(
                            refiner=RefinerConfig(
                                provider="agy",
                                include_git_status=False,
                                general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                            )
                        ),
                        env=env,
                        runtime_dir=rt_dir,
                    )
                    try:
                        r1 = ref.refine("第一轮通用短句", mode="general", general_history=large_gh)
                        self.assertEqual(r1.used_fallback, "")
                        st = ref._threads[("avi-general:global", "general")]
                        cid1 = st.conversation_id
                        ph1 = st.prompt_hash
                        self.assertTrue(cid1)
                        self.assertEqual(st.system_prompt_appended, init_cap == "1")

                        self.assertEqual(ref.evict_connections(), 1)
                        self.assertTrue(ref._wait_bg_stop_threads(timeout_sec=5.0, join_all=True))
                        env["AGY_TEST_SYS_PROMPT_APPEND"] = next_cap
                        prewarm_pid: int | None = None
                        if use_prewarm:
                            ref.prepare_session("avi-general:global")
                            dl = time.monotonic() + 5.0
                            while time.monotonic() < dl:
                                with ref._state_lock:
                                    if ref._worker is not None and not ref._worker_busy:
                                        break
                                time.sleep(0.01)
                            self.assertIsNotNone(ref._worker)
                            self.assertEqual(
                                ref._worker.supports_system_prompt_append,  # type: ignore[union-attr]
                                next_cap == "1",
                            )
                            prewarm_pid = ref._worker.proc.pid  # type: ignore[union-attr]

                        r2 = ref.refine(long_draft, mode="general", general_history=large_gh)
                        self.assertEqual(r2.used_fallback, "")
                        self.assertNotEqual(st.conversation_id, cid1)
                        self.assertEqual(st.prompt_hash, ph1)
                        self.assertEqual(st.turn_count, 1)
                        self.assertEqual(st.system_prompt_appended, next_cap == "1")
                        if prewarm_pid is not None:
                            self.assertEqual(ref._worker.proc.pid, prewarm_pid)  # type: ignore[union-attr]
                    finally:
                        ref.close()

                    events = _read_jsonl(log_file)
                    spawns = [e for e in events if e["event"] == "spawn"]
                    rpcs = [e for e in events if e["event"] == "rpc"]
                    resume_calls = [e for e in rpcs if e["method"] == "session/resume"]
                    new_calls = [e for e in rpcs if e["method"] == "session/new"]
                    prompt_calls = [
                        e["params"]["prompt"][0]["text"]
                        for e in rpcs
                        if e["method"] == "session/prompt"
                    ]

                    self.assertEqual(len(spawns), 2)
                    self.assertEqual(resume_calls, [])
                    self.assertEqual(len(new_calls), 2)
                    self.assertEqual(len(prompt_calls), 2)

                    p1, p2 = prompt_calls
                    for p_txt in (p1, p2):
                        self.assertIn('<personal_dictation_log read_only="true">', p_txt)
                        self.assertIn(large_gh[0], p_txt)
                        self.assertIn("</personal_dictation_log>", p_txt)

                    self.assertTrue(p2.startswith(_AGY_PROMPT_PREFIX))
                    self.assertTrue(p2.endswith(prompts.REFINER_TASK_REMINDER_INLINE))
                    self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE, p2)
                    rebuilt_p2_by_cap[(use_prewarm, next_cap)] = p2
                    if next_cap == "0":
                        self.assertNotIn("_meta", new_calls[1]["params"])
                        self.assertIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, p2)
                    else:
                        sp_meta = (
                            new_calls[1]["params"]
                            .get("_meta", {})
                            .get("antigravity", {})
                            .get("systemPrompt", {})
                        )
                        sp_append = sp_meta.get("append", "")
                        self.assertIn(
                            prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT,
                            sp_append,
                        )
                        self.assertNotIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, p2)
                        rebuilt_sys_append_by_prewarm[use_prewarm] = sp_append

        for use_prewarm in (False, True):
            sys_app = rebuilt_sys_append_by_prewarm[use_prewarm]
            expected_prefix = f"{_AGY_PROMPT_PREFIX}{sys_app}\n\n"
            legacy_rebuilt = rebuilt_p2_by_cap[(use_prewarm, "0")]
            native_rebuilt = rebuilt_p2_by_cap[(use_prewarm, "1")]
            self.assertTrue(legacy_rebuilt.startswith(expected_prefix))
            self.assertEqual(
                native_rebuilt,
                f"{_AGY_PROMPT_PREFIX}{legacy_rebuilt[len(expected_prefix):]}",
            )

        # 2. extra_instructions change on ("avi-general:global", "general") triggers cold rebuild
        #    with updated systemPrompt.append and never triggers Gate B
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_SYS_PROMPT_APPEND"] = "1"
            ref = AgyRefiner(
                Config(
                    refiner=RefinerConfig(
                        provider="agy",
                        include_git_status=False,
                        general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                    )
                ),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("原始通用提示词", mode="general", general_history=large_gh)
                self.assertEqual(r1.used_fallback, "")
                st = ref._threads[("avi-general:global", "general")]
                cid1 = st.conversation_id
                ph1 = st.prompt_hash
                self.assertTrue(st.system_prompt_appended)

                ref.cfg = Config(
                    refiner=RefinerConfig(
                        provider="agy",
                        include_git_status=False,
                        extra_instructions=("Preserve natural spoken cadence",),
                        general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                    )
                )
                r2 = ref.refine(long_draft, mode="general", general_history=large_gh)
                self.assertEqual(r2.used_fallback, "")
                self.assertNotEqual(st.conversation_id, cid1)
                self.assertNotEqual(st.prompt_hash, ph1)
                self.assertEqual(st.turn_count, 1)
                self.assertTrue(st.system_prompt_appended)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            new_calls = [e["params"] for e in rpcs if e["method"] == "session/new"]
            resume_calls = [e for e in rpcs if e["method"] == "session/resume"]
            prompt_calls = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(new_calls), 2)
            self.assertEqual(resume_calls, [])
            self.assertEqual(len(prompt_calls), 2)
            append2 = new_calls[1].get("_meta", {}).get("antigravity", {}).get("systemPrompt", {}).get("append", "")
            self.assertIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, append2)
            self.assertIn("Preserve natural spoken cadence", append2)
            self.assertTrue(prompt_calls[1].startswith(_AGY_PROMPT_PREFIX))
            self.assertNotIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, prompt_calls[1])
            self.assertIn('<personal_dictation_log read_only="true">', prompt_calls[1])
            self.assertIn(large_gh[0], prompt_calls[1])
            self.assertIn("</personal_dictation_log>", prompt_calls[1])
            self.assertTrue(prompt_calls[1].endswith(prompts.REFINER_TASK_REMINDER_INLINE))
            self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE, prompt_calls[1])

    def test_agy_general_history_scope_app_system_prompt_append(self) -> None:
        from agent_voice_input.config import GeneralHistoryConfig

        long_draft = "按应用分桶通用长草稿" * 45  # 450 chars (>= Gate B 400)
        gh1 = "[12-17 11:00 Notes] 第一条按应用历史"
        gh2 = "[12-17 11:01 Notes] 第二条按应用历史"

        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_SYS_PROMPT_APPEND"] = "1"
            ref = AgyRefiner(
                Config(
                    refiner=RefinerConfig(
                        provider="agy",
                        include_git_status=False,
                        general_history=GeneralHistoryConfig(enabled=True, scope="app"),
                    )
                ),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine(long_draft, mode="general", general_history=(gh1,))
                self.assertEqual(r1.used_fallback, "")
                r2 = ref.refine(long_draft, mode="general", general_history=(f"{gh1}\n\n{gh2}",))
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(ref._threads, {})
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            new_calls = [e["params"] for e in rpcs if e["method"] == "session/new"]
            resume_calls = [e for e in rpcs if e["method"] == "session/resume"]
            prompt_rpcs = [e["params"] for e in rpcs if e["method"] == "session/prompt"]

            self.assertEqual(len(new_calls), 2)
            self.assertEqual(resume_calls, [])
            self.assertEqual(len(prompt_rpcs), 2)
            self.assertNotEqual(prompt_rpcs[0]["sessionId"], prompt_rpcs[1]["sessionId"])

            for nc in new_calls:
                sp_append = nc.get("_meta", {}).get("antigravity", {}).get("systemPrompt", {}).get("append", "")
                self.assertIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, sp_append)

            p1 = prompt_rpcs[0]["prompt"][0]["text"]
            p2 = prompt_rpcs[1]["prompt"][0]["text"]
            for p_txt, expected_entries in ((p1, (gh1,)), (p2, (gh1, gh2))):
                self.assertTrue(p_txt.startswith(_AGY_PROMPT_PREFIX))
                self.assertNotIn(prompts.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT, p_txt)
                self.assertIn('<personal_dictation_log read_only="true">', p_txt)
                for entry in expected_entries:
                    self.assertIn(entry, p_txt)
                self.assertIn("</personal_dictation_log>", p_txt)
                self.assertTrue(p_txt.endswith(prompts.REFINER_TASK_REMINDER_INLINE))
                self.assertNotIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE, p_txt)

    def test_agy_default_model_lightweight_fallback_selection_and_fail_closed(self) -> None:
        # Step 0: exact match on default path returns requested model unchanged (even if boron/lithium exist)
        self.assertEqual(
            _agy_match_model(
                "gemini-helium",
                ["gemini-boron", "gemini-lithium", "Gemini-Helium", "gemini-4-hydrogen"],
                model_explicit=False,
            ),
            ("Gemini-Helium", None),
        )

        # Step 1: full priority chain boron > beryllium > lithium > hydrogen > helium > flash-lite > flash
        self.assertEqual(
            _agy_match_model(
                "gemini-4-hydrogen",
                [
                    "gemini-5-flash",
                    "gemini-5-helium",
                    "gemini-4-flash-lite",
                    "gemini-5-hydrogen",
                    "gemini-lithium",
                    "gemini-beryllium",
                    "gemini-boron",
                ],
                model_explicit=False,
            ),
            ("gemini-boron", None),
        )
        self.assertEqual(
            _agy_match_model(
                "gemini-4-hydrogen",
                ["gemini-4-flash", "gemini-5-helium", "gemini-5-hydrogen", "gemini-lithium"],
                model_explicit=False,
            ),
            ("gemini-lithium", None),
        )
        self.assertEqual(
            _agy_match_model(
                "gemini-4-hydrogen",
                ["gemini-4-flash", "gemini-5-helium", "gemini-5-hydrogen"],
                model_explicit=False,
            ),
            ("gemini-5-hydrogen", None),
        )
        self.assertEqual(
            _agy_match_model(
                "gemini-4-hydrogen",
                ["gemini-4-flash", "gemini-4-flash-lite", "gemini-5-helium"],
                model_explicit=False,
            ),
            ("gemini-5-helium", None),
        )
        self.assertEqual(
            _agy_match_model(
                "gemini-4-hydrogen",
                ["gemini-5-flash", "gemini-4-flash-lite"],
                model_explicit=False,
            ),
            ("gemini-4-flash-lite", None),
        )
        self.assertEqual(
            _agy_match_model(
                "gemini-4-hydrogen",
                ["gemini-4-neon", "gemini-4-flash", "gemini-5-flash", "gemini-4.5-flash"],
                model_explicit=False,
            ),
            ("gemini-5-flash", None),
        )
        # Same tier: major/minor version descending, then available_models original order
        self.assertEqual(
            _agy_match_model(
                "gemini-helium",
                ["gemini-4-flash", "gemini-4.5-flash", "gemini-4.2-flash"],
                model_explicit=False,
            ),
            ("gemini-4.5-flash", None),
        )
        self.assertEqual(
            _agy_match_model(
                "gemini-helium",
                ["gemini-helium-alpha", "gemini-helium-beta"],
                model_explicit=False,
            ),
            ("gemini-helium-alpha", None),
        )
        self.assertEqual(
            _agy_match_model(
                "gemini-helium",
                ["gemini-helium-2", "gemini-helium-3"],
                model_explicit=False,
            ),
            ("gemini-helium-3", None),
        )
        # Date suffixes (-09-2025, -05-20, -2025-09, -2025-09-20) must NOT be misparsed as model versions
        self.assertEqual(_agy_extract_model_version("gemini-flash-preview-09-2025"), (0, 0))
        self.assertEqual(_agy_extract_model_version("gemini-flash-preview-05-20"), (0, 0))
        self.assertEqual(_agy_extract_model_version("gemini-flash-2025-09"), (0, 0))
        self.assertEqual(_agy_extract_model_version("gemini-flash-2025-09-20"), (0, 0))
        self.assertEqual(_agy_extract_model_version("gemini-flash-09"), (0, 0))
        self.assertEqual(_agy_extract_model_version("gemini-flash-0.5"), (0, 5))
        self.assertEqual(_agy_extract_model_version("gemini-flash-3.5-preview-09-2025"), (3, 5))
        self.assertEqual(
            _agy_match_model(
                "gemini-helium",
                ["gemini-flash-preview-09-2025", "gemini-flash-3.5"],
                model_explicit=False,
            ),
            ("gemini-flash-3.5", None),
        )
        self.assertEqual(
            _agy_match_model(
                "gemini-helium",
                ["gemini-flash-preview-05-20", "gemini-flash-2"],
                model_explicit=False,
            ),
            ("gemini-flash-2", None),
        )
        self.assertEqual(_agy_safe_model_label(""), "")

        # Step 2: fail-closed when only expensive / non-lightweight models remain
        expensive_only = [
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-pro-orchestrator-neon",
            "claude-opus-5-5",
            "claude-sonnet-4",
            "gemini-3-pro",
            "gemini-4-ultra-flash",
            "gemini-4-pro-helium",
            "gpt-oss-120b-medium",
        ]
        with self.assertRaises(_AgyRpcError) as cm_fc:
            _agy_match_model("gemini-helium", expensive_only, model_explicit=False)
        self.assertEqual(cm_fc.exception.source, "config")
        for m in ("gemini-4-neon", "gemini-4-carbon", "claude-opus-5-5"):
            self.assertIn(m, str(cm_fc.exception))

        # Explicit model=True NEVER falls back even when lightweight candidates exist
        with self.assertRaises(_AgyRpcError) as cm_exp:
            _agy_match_model(
                "gemini-helium",
                ["gemini-lithium", "gemini-4-hydrogen", "gemini-4-flash"],
                model_explicit=True,
            )
        self.assertEqual(cm_exp.exception.source, "config")
        self.assertIn("gemini-helium", str(cm_exp.exception))

    def test_agy_default_fallback_end_to_end_hot_session_and_cli_ping(self) -> None:
        # 1. Default refiner.model falls back to gemini-lithium, logs concisely, keeps thought_level (minimal->low),
        #    propagates resolved_model to RefinerResult.model and loaded_sessions on warm turn 2.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_MODELS"] = json.dumps(
                ["gemini-4-carbon", "gemini-helium", "gemini-lithium", "gemini-4-flash"]
            )
            cfg_default = Config(
                refiner=RefinerConfig(
                    provider="agy",
                    effort="minimal",
                    include_git_status=False,
                )
            )
            self.assertFalse(cfg_default.refiner.has_explicit_model("agy"))
            ref = AgyRefiner(cfg_default, env=env, runtime_dir=rt_dir)
            try:
                with self.assertLogs("agent_voice_input.refiner_agy", level="INFO") as log_cm:
                    r1 = ref.refine("第一句测试", session_key="sess-fb-1")
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.model, "gemini-lithium")
                self.assertTrue(
                    any("gemini-4-hydrogen" in msg and "gemini-lithium" in msg for msg in log_cm.output),
                    log_cm.output,
                )

                # Warm turn 2 hits loaded_sessions hot path and keeps resolved_model == gemini-lithium
                r2 = ref.refine("第二句测试", session_key="sess-fb-1")
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.model, "gemini-lithium")
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            set_opts = [e["params"] for e in rpcs if e["method"] == "session/set_config_option"]
            self.assertEqual(
                [(p["configId"], p["value"]) for p in set_opts],
                [("model", "gemini-lithium"), ("thought_level", "low")],
            )

        # 2. Default path fail-closed when only expensive models exist
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_MODELS"] = json.dumps(
                ["gemini-4-neon", "gemini-4-carbon", "gemini-pro-orchestrator-neon", "claude-opus-5-5"]
            )
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res = ref.refine("高配兜底拒升级")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("no lightweight Gemini fallback", res.warning)
            finally:
                ref.close()

        # 3. Explicit refiner.model = "gemini-helium" strictly fails closed without falling back
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_MODELS"] = json.dumps(["gemini-4-hydrogen", "gemini-lithium"])
            cfg_explicit = Config(
                refiner=RefinerConfig(
                    provider="agy",
                    model="gemini-helium",
                    include_git_status=False,
                )
            )
            self.assertTrue(cfg_explicit.refiner.has_explicit_model("agy"))
            ref = AgyRefiner(cfg_explicit, env=env, runtime_dir=rt_dir)
            try:
                res = ref.refine("显式模型拒绝回退")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("unknown agy model 'gemini-helium'", res.warning)
            finally:
                ref.close()

        # 4. cli_ping._probe_stage_ping preserves model_explicit=False for default agy and True for explicit agy
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_MODELS"] = json.dumps(["gemini-4-carbon", "gemini-helium", "gemini-lithium"])
            env["AGENT_VOICE_INPUT_RUNTIME_DIR"] = str(rt_dir)
            creds = resolve_credentials(Config(), env)

            cfg_def = Config(refiner=RefinerConfig(provider="agy", include_git_status=False))
            st_def, _, msg_def = cli_ping._probe_stage_ping(
                stage="refiner",
                provider="agy",
                cfg=cfg_def,
                creds=creds,
                env=env,
                base_url="",
                transport=None,
                cache={},
                target_model="gemini-4-hydrogen",
                timeout_sec=10.0,
                allow_inference=True,
            )
            self.assertEqual(st_def, "OK", msg_def)
            self.assertIn("model=gemini-lithium", msg_def)

            st_def_empty, _, msg_def_empty = cli_ping._probe_stage_ping(
                stage="refiner",
                provider="agy",
                cfg=cfg_def,
                creds=creds,
                env=env,
                base_url="",
                transport=None,
                cache={},
                target_model="",
                timeout_sec=10.0,
                allow_inference=True,
            )
            self.assertEqual(st_def_empty, "OK", msg_def_empty)
            self.assertIn("model=gemini-lithium", msg_def_empty)

            cfg_exp = Config(
                refiner=RefinerConfig(
                    provider="agy",
                    model="gemini-4-hydrogen",
                    include_git_status=False,
                )
            )
            st_exp, _, msg_exp = cli_ping._probe_stage_ping(
                stage="refiner",
                provider="agy",
                cfg=cfg_exp,
                creds=creds,
                env=env,
                base_url="",
                transport=None,
                cache={},
                target_model="gemini-4-hydrogen",
                timeout_sec=10.0,
                allow_inference=True,
            )
            self.assertEqual(st_exp, "FAIL", msg_exp)
            self.assertIn("unknown agy model 'gemini-4-hydrogen'", msg_exp)

    def test_agy_config_switch_verification_attempted_model_tracking_and_log_redaction(self) -> None:
        # 1. Explicit model switch mismatch fails closed: never sends session/prompt or writes loaded_sessions
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="ignore_model_switch")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", model="gemini-helium", max_retries=2, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res = ref.refine("显式切模冲突", session_key="sess-mm-exp")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.retries, 0)
                self.assertIn("did not take effect", res.warning)
                self.assertIn("gemini-4-carbon", res.warning)
                self.assertIsNone(ref._worker)
            finally:
                ref.close()
            methods = [e["method"] for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            self.assertNotIn("session/prompt", methods)

        # 2. Default fallback model switch mismatch fails closed: never sends session/prompt or writes loaded_sessions
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="ignore_model_switch")
            env["AGY_TEST_MODELS"] = json.dumps(["gemini-4-carbon", "gemini-lithium"])
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res = ref.refine("默认回退切模冲突", session_key="sess-mm-def")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.retries, 0)
                self.assertIn("gemini-lithium", res.warning)
                self.assertIn("gemini-4-carbon", res.warning)
                self.assertIsNone(ref._worker)
            finally:
                ref.close()
            methods = [e["method"] for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            self.assertNotIn("session/prompt", methods)

        # 3. thought_level switch mismatch fails closed: never sends session/prompt or writes loaded_sessions
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="ignore_tl_switch")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", effort="low", max_retries=2, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res = ref.refine("思考档切模冲突", session_key="sess-tl-mm")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.retries, 0)
                self.assertIn("thought_level switch", res.warning)
                self.assertIn("high", res.warning)
                self.assertIsNone(ref._worker)
            finally:
                ref.close()
            methods = [e["method"] for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            self.assertNotIn("session/prompt", methods)

        # 3b. thought_level switch reply silently reverting model fails closed (source="config", zero inference, no loaded_sessions)
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="tl_reverts_model")
            env["AGY_TEST_MODELS"] = json.dumps(["gemini-4-carbon", "gemini-lithium"])
            ref = AgyRefiner(
                Config(
                    refiner=RefinerConfig(
                        provider="agy",
                        model="gemini-lithium",
                        effort="low",
                        max_retries=2,
                        include_git_status=False,
                    )
                ),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res = ref.refine("切思考档模型漂移回归", session_key="sess-tl-model-drift")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.retries, 0)
                self.assertIn("thought_level switch changed model", res.warning)
                self.assertIn("gemini-lithium", res.warning)
                self.assertIn("gemini-4-carbon", res.warning)
                self.assertIsNone(ref._worker)
                # Direct internal assertion on source="config" and zero loaded_sessions pollution
                workdir = ref._ensure_agent_workdir()
                with self.assertRaises(_AgyRpcError) as cm_rpc:
                    ref._run_acp_session(
                        agy_bin=env["AGY_BIN"],
                        workdir=workdir,
                        timeout_sec=10.0,
                        prompt_text="切思考档模型漂移直接检查",
                        requested_model="gemini-lithium",
                        model_explicit=True,
                        requested_effort="low",
                        effort_explicit=True,
                    )
                self.assertEqual(cm_rpc.exception.source, "config")
                self.assertIn("gemini-lithium", str(cm_rpc.exception))
                self.assertIn("gemini-4-carbon", str(cm_rpc.exception))
                if ref._worker is not None:
                    self.assertEqual(ref._worker.loaded_sessions, {})
            finally:
                ref.close()
            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            methods = [e["method"] for e in rpcs]
            self.assertNotIn("session/prompt", methods)
            cfg_calls = [
                (e["params"].get("configId"), e["params"].get("value"))
                for e in rpcs
                if e.get("method") == "session/set_config_option"
            ]
            self.assertIn(("model", "gemini-lithium"), cfg_calls)
            self.assertIn(("thought_level", "low"), cfg_calls)

        # 4. doctor --ping (allow_inference=True) also fails closed on model / thought_level mismatch
        for scen, expected_msg in (
            ("ignore_model_switch", "model switch"),
            ("ignore_tl_switch", "thought_level switch"),
            ("tl_reverts_model", "thought_level switch changed model"),
        ):
            with tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario=scen)
                env["AGY_TEST_MODELS"] = json.dumps(["gemini-4-carbon", "gemini-lithium"])
                env["AGENT_VOICE_INPUT_RUNTIME_DIR"] = str(rt_dir)
                creds = resolve_credentials(Config(), env)
                st, _, msg = cli_ping._probe_stage_ping(
                    stage="refiner",
                    provider="agy",
                    cfg=Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                    creds=creds,
                    env=env,
                    base_url="",
                    transport=None,
                    cache={},
                    target_model="gemini-4-hydrogen",
                    timeout_sec=10.0,
                    allow_inference=True,
                )
                self.assertEqual(st, "FAIL", msg)
                self.assertIn(expected_msg, msg)
                methods = [e["method"] for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                self.assertNotIn("session/prompt", methods)

        # 5. set_config_option returning {} without configOptions still succeeds cleanly
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="set_config_no_options")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res = ref.refine("无回包配置选项")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.model, "gemini-4-hydrogen")
            finally:
                ref.close()

        # 6. Cold turn inference failure records actual attempted fallback model (gemini-lithium, not gemini-helium)
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="empty_always")
            env["AGY_TEST_MODELS"] = json.dumps(["gemini-4-carbon", "gemini-lithium"])
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res = ref.refine("冷轮空回答归因", session_key="sess-fail-cold")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.model, "gemini-lithium")
            finally:
                ref.close()

        # 7. Hot turn (loaded_sessions hit) inference failure records actual fallback model
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="empty_on_prompt2")
            env["AGY_TEST_MODELS"] = json.dumps(["gemini-4-carbon", "gemini-lithium"])
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("热轮首轮", session_key="sess-fail-hot")
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.model, "gemini-lithium")
                r2 = ref.refine("热轮次轮空回答", session_key="sess-fail-hot")
                self.assertEqual(r2.used_fallback, "asr_draft")
                self.assertEqual(r2.model, "gemini-lithium")
            finally:
                ref.close()
            rpcs = [e["method"] for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            self.assertEqual(rpcs.count("session/prompt"), 2)
            self.assertEqual(rpcs.count("session/new"), 1)

        # 8. Fallback log and probe_ping redact secret-like tokens and cap length (<= 128 chars)
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            fake_secret = "sk-proj-" + ("z" * 28)
            dirty_model = f"gemini-lithium-{fake_secret} " + ("x" * 160)
            env["AGY_TEST_MODELS"] = json.dumps(["gemini-4-carbon", dirty_model])
            env["AGENT_VOICE_INPUT_RUNTIME_DIR"] = str(rt_dir)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                with self.assertLogs("agent_voice_input.refiner_agy", level="INFO") as log_cm:
                    res = ref.refine("脱敏日志验证")
                self.assertEqual(res.used_fallback, "")
                joined_logs = "\n".join(log_cm.output)
                self.assertIn("[REDACTED]", joined_logs)
                self.assertNotIn(fake_secret, joined_logs)
                self.assertIn("...", joined_logs)

                st_p, _, msg_p = ref.probe_ping(timeout_sec=10.0, allow_inference=True)
                self.assertEqual(st_p, "OK", msg_p)
                self.assertIn("[REDACTED]", msg_p)
                self.assertNotIn(fake_secret, msg_p)
                self.assertIn("...", msg_p)
            finally:
                ref.close()

    def test_draft_backfilled_skips_session_commit_and_forces_fresh_session(self) -> None:
        """Unclosed hotword protocol backfill (draft_backfilled=True) must never commit conversation_id or reuse polluted session."""
        # 1) Cold turn 1 triggers draft_backfilled=True -> thread_state stays empty, worker reaped, turn 2 cold-starts fresh CID.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="unclosed_hotword_on_prompt1")
            cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False))
            ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
            try:
                r1 = ref.refine("把 Kestrel 加进词库", session_key="sess-backfill-1")
                self.assertEqual(r1.used_fallback, "")
                self.assertTrue(r1.draft_backfilled)
                self.assertEqual(r1.text, "把 Kestrel 加进词库")
                # Session state must NOT be committed and polluted worker must NOT be kept alive.
                st1 = ref._get_thread_state(("sess-backfill-1", "agent"))
                self.assertEqual(st1.conversation_id, "")
                self.assertIsNone(ref._worker)

                r2 = ref.refine("第二句正常精修", session_key="sess-backfill-1")
                self.assertEqual(r2.used_fallback, "")
                self.assertFalse(r2.draft_backfilled)
                self.assertIn("第二句正常精修", r2.text)
                st2 = ref._get_thread_state(("sess-backfill-1", "agent"))
                self.assertTrue(bool(st2.conversation_id))
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            methods = [e["method"] for e in rpcs]
            self.assertEqual(methods.count("session/new"), 2)
            self.assertEqual(methods.count("session/resume"), 0)
            prompt_sids = [e["params"]["sessionId"] for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(prompt_sids), 2)
            self.assertNotEqual(prompt_sids[0], prompt_sids[1])

        # 2) Hot turn 2 triggers draft_backfilled=True after clean turn 1 -> clears committed CID; turn 3 cold-starts fresh CID.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="unclosed_hotword_on_prompt2")
            cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False))
            ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
            try:
                r1 = ref.refine("第一句正常精修", session_key="sess-backfill-hot")
                self.assertEqual(r1.used_fallback, "")
                self.assertFalse(r1.draft_backfilled)
                cid1 = ref._get_thread_state(("sess-backfill-hot", "agent")).conversation_id
                self.assertTrue(bool(cid1))

                r2 = ref.refine("第二句未闭合热词", session_key="sess-backfill-hot")
                self.assertEqual(r2.used_fallback, "")
                self.assertTrue(r2.draft_backfilled)
                self.assertEqual(r2.text, "第二句未闭合热词")
                self.assertEqual(ref._get_thread_state(("sess-backfill-hot", "agent")).conversation_id, "")
                self.assertIsNone(ref._worker)

                r3 = ref.refine("第三句恢复干净会话", session_key="sess-backfill-hot")
                self.assertEqual(r3.used_fallback, "")
                self.assertFalse(r3.draft_backfilled)
                cid3 = ref._get_thread_state(("sess-backfill-hot", "agent")).conversation_id
                self.assertTrue(bool(cid3))
                self.assertNotEqual(cid3, cid1)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            methods = [e["method"] for e in rpcs]
            self.assertEqual(methods.count("session/new"), 2)
            self.assertEqual(methods.count("session/resume"), 0)
            prompt_sids = [e["params"]["sessionId"] for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(prompt_sids), 3)
            self.assertEqual(prompt_sids[0], prompt_sids[1])
            self.assertNotEqual(prompt_sids[2], prompt_sids[0])

    def test_expanded_refusal_stops_zero_retry_and_never_resume_session(self) -> None:
        for stop_reason in (
            "prohibited_content",
            "blocklist",
            "recitation",
            "spii",
            "image_safety",
            "model_armor",
            "jailbreak",
        ):
            with self.subTest(stop_reason=stop_reason), tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario="custom_stop_reason")
                env["AGY_TEST_STOP_REASON"] = stop_reason
                cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False))
                ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
                try:
                    r1 = ref.refine("需要精修的文本", session_key="sess-agy-stop")
                    self.assertEqual(r1.used_fallback, "asr_draft")
                    self.assertIn("agy refused the refinement turn", r1.warning)
                    self.assertIsNone(ref._worker)
                    rpcs1 = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                    self.assertEqual([e["method"] for e in rpcs1].count("session/prompt"), 1)

                    r2 = ref.refine("下一句正常精修", session_key="sess-agy-stop")
                    self.assertEqual(r2.used_fallback, "")
                    rpcs2 = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                    methods2 = [e["method"] for e in rpcs2]
                    self.assertEqual(methods2.count("session/new"), 2)
                    self.assertEqual(methods2.count("session/resume"), 0)
                finally:
                    ref.close()

    def test_eof_agy_error_policy_and_resume_policy_zero_retry_clears_cid(self) -> None:
        # 1) EOF with AGY_ERROR JSON carrying policy code, numeric code + policy reason, or type + policy status -> 0 retries
        eof_payloads = (
            ("direct_code", {"code": "content_policy_violation", "type": "safety", "message": "blocked"}),
            ("numeric_code_with_reason", {"code": 403, "reason": "content_policy_violation", "message": "Request denied"}),
            ("type_with_policy_status", {"type": "api_error", "status": "moderation_blocked", "message": "Request denied"}),
        )
        for case_name, payload in eof_payloads:
            with self.subTest(eof_case=case_name), tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario="eof_agy_error_policy_block")
                env["AGY_TEST_ERR_DATA"] = json.dumps(payload)
                cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False))
                ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
                try:
                    r1 = ref.refine("触发 EOF AGY_ERROR 策略阻断", session_key="sess-eof-pol")
                    self.assertEqual(r1.used_fallback, "asr_draft")
                    self.assertIn("Gemini safety filter blocked", r1.warning)
                    self.assertIsNone(ref._worker)
                    rpcs1 = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                    self.assertEqual([e["method"] for e in rpcs1].count("session/prompt"), 1)
                finally:
                    ref.close()

        # 1b) EOF AGY_ERROR with exact Gemini filter message AND separate detail field -> 0 retries AND clears CID
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="eof_agy_error_policy_block")
            env["AGY_TEST_EOF_PROMPT_IDX"] = "2"
            env["AGY_TEST_ERR_DATA"] = json.dumps(
                {
                    "code": 403,
                    "message": "This request was blocked by Gemini's filters",
                    "detail": "Request denied",
                }
            )
            cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False))
            ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
            try:
                r1 = ref.refine("第一句建立会话", session_key="sess-eof-exact-filter")
                self.assertEqual(r1.used_fallback, "")
                self.assertTrue(bool(ref._get_thread_state(("sess-eof-exact-filter", "agent")).conversation_id))

                r2 = ref.refine("触发精确过滤消息加detail", session_key="sess-eof-exact-filter")
                self.assertEqual(r2.used_fallback, "asr_draft")
                self.assertIn("Gemini safety filter blocked", r2.warning)
                self.assertIsNone(ref._worker)
                self.assertEqual(ref._get_thread_state(("sess-eof-exact-filter", "agent")).conversation_id, "")
                rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                self.assertEqual([e["method"] for e in rpcs].count("session/prompt"), 2)
            finally:
                ref.close()

        # 2) session/resume -32600 / -32602 (including numeric code + policy reason) AND refusal before prompt:
        #    MUST NOT cold-retry in same turn, MUST clear CID so next turn opens a brand-new session
        for case_name, scen, extra_env, exp_warn in (
            ("resume_32600_code", "resume_policy_block_32600", {}, "Gemini safety filter blocked"),
            (
                "resume_32602_numeric_code_with_reason",
                "resume_policy_block_32600",
                {
                    "AGY_TEST_ERR_CODE": "-32602",
                    "AGY_TEST_ERR_DATA": json.dumps({"code": 403, "reason": "content_policy_violation"}),
                },
                "Gemini safety filter blocked",
            ),
            ("resume_refusal", "resume_refusal_before_prompt", {}, "agy refused the refinement turn"),
        ):
            with self.subTest(scenario=case_name), tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario=scen)
                env.update(extra_env)
                cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False))
                ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
                try:
                    # Turn 1 establishes a valid CID; clear loaded_sessions on live worker so Turn 2 invokes session/resume
                    r1 = ref.refine("第一句建立会话", session_key="sess-res-pol")
                    self.assertEqual(r1.used_fallback, "")
                    cid1 = ref._get_thread_state(("sess-res-pol", "agent")).conversation_id
                    self.assertTrue(bool(cid1))
                    assert ref._worker is not None
                    ref._worker.loaded_sessions.clear()

                    # Turn 2 hits policy/refusal during session/resume -> 0 retries, NO same-turn cold fallback, CID cleared
                    r2 = ref.refine("第二句恢复遇策略阻断", session_key="sess-res-pol")
                    self.assertEqual(r2.used_fallback, "asr_draft")
                    self.assertIn(exp_warn, r2.warning)
                    self.assertIsNone(ref._worker)
                    self.assertEqual(ref._get_thread_state(("sess-res-pol", "agent")).conversation_id, "")
                    rpcs2 = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                    methods2 = [e["method"] for e in rpcs2]
                    self.assertEqual(methods2.count("session/new"), 1)
                    self.assertEqual(methods2.count("session/resume"), 1)
                    self.assertEqual(methods2.count("session/prompt"), 1)

                    # Turn 3 MUST open a fresh session/new (NEVER attempt session/resume again on old CID)
                    r3 = ref.refine("第三句开启新会话", session_key="sess-res-pol")
                    self.assertEqual(r3.used_fallback, "")
                    cid3 = ref._get_thread_state(("sess-res-pol", "agent")).conversation_id
                    self.assertTrue(bool(cid3))
                    self.assertNotEqual(cid3, cid1)
                    rpcs3 = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                    methods3 = [e["method"] for e in rpcs3]
                    self.assertEqual(methods3.count("session/new"), 2)
                    self.assertEqual(methods3.count("session/resume"), 1)
                finally:
                    ref.close()

    def test_rpc_policy_block_zero_retry_discards_worker_and_fresh_session(self) -> None:
        cases = (
            ("raw_msg", "HTTP 400 content_policy_violation", {}),
            ("edata_msg", "upstream error", {"message": "rejected as a result of our safety system"}),
            ("edata_resp", "upstream error", {"response": "MODEL_ARMOR blocked request"}),
            ("edata_code", "upstream error", {"code": "DataInspectionFailed"}),
            ("edata_numeric_code_with_reason", "Request denied", {"code": 403, "reason": "content_policy_violation"}),
            ("edata_type_with_status", "Request denied", {"type": "api_error", "status": "moderation_blocked"}),
        )
        for case_name, err_msg, err_data in cases:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario="rpc_error_policy_block")
                env["AGY_TEST_ERR_MSG"] = err_msg
                env["AGY_TEST_ERR_DATA"] = json.dumps(err_data)
                cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False))
                ref = AgyRefiner(cfg, env=env, runtime_dir=rt_dir)
                try:
                    r1 = ref.refine("测试策略阻断", session_key="sess-agy-rpc-pol")
                    self.assertEqual(r1.used_fallback, "asr_draft")
                    self.assertIn("Gemini safety filter blocked", r1.warning)
                    self.assertIsNone(ref._worker)
                    rpcs1 = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                    self.assertEqual([e["method"] for e in rpcs1].count("session/prompt"), 1)

                    r2 = ref.refine("后续正常文本", session_key="sess-agy-rpc-pol")
                    self.assertEqual(r2.used_fallback, "")
                    rpcs2 = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                    methods2 = [e["method"] for e in rpcs2]
                    self.assertEqual(methods2.count("session/new"), 2)
                    self.assertEqual(methods2.count("session/resume"), 0)
                finally:
                    ref.close()

    def test_phase1_iso_dir_lock_concurrency_orphan_cleanup_and_nofollow(self) -> None:
        """Per-instance exclusive iso dir, sibling .lock protection, legacy/stray orphan reclamation, no-follow symlink safety & probe isolation."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            iso_parent = rt_dir / "agy-refiner" / "iso"
            iso_parent.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(rt_dir, 0o700)
                os.chmod(rt_dir / "agy-refiner", 0o700)
                os.chmod(iso_parent, 0o700)

            # Outside sentinel files/dirs that MUST NEVER be touched even if symlinks point to them
            outside_dir = root / "outside_protected"
            outside_dir.mkdir()
            outside_secret = outside_dir / "secret.txt"
            outside_secret.write_text("MUST_SURVIVE", encoding="utf-8")

            # 1a. Unlocked dead orphan directory with sibling <id>.lock
            orphan_dir = iso_parent / "99999-1-deadbeef"
            orphan_sib_lock = iso_parent / f"99999-1-deadbeef{_AGY_ISO_LOCK_SUFFIX}"
            (orphan_dir / _AGY_ISO_APP_DIR_NAME / "brain" / "old-sid").mkdir(parents=True)
            (orphan_dir / _AGY_ISO_APP_DIR_NAME / "brain" / "old-sid" / "f.txt").write_text("stale", encoding="utf-8")
            orphan_sib_lock.write_text("", encoding="utf-8")
            # Symlink inside orphan dir pointing to outside_secret & outside_dir (best-effort on Windows without symlink privilege)
            symlinks_created = False
            try:
                os.symlink(str(outside_secret), str(orphan_dir / _AGY_ISO_APP_DIR_NAME / "escape_file"))
                os.symlink(str(outside_dir), str(orphan_dir / _AGY_ISO_APP_DIR_NAME / "escape_dir"))
                symlinks_created = True
            except OSError:
                pass

            # 1b. Legacy pre-R1 orphan dir with internal <id>/.lock + stray sibling <id>.lock without dir
            legacy_orphan_dir = iso_parent / "77777-1-beadface"
            (legacy_orphan_dir / _AGY_ISO_APP_DIR_NAME).mkdir(parents=True)
            (legacy_orphan_dir / _AGY_ISO_LEGACY_LOCK_NAME).write_text("", encoding="utf-8")
            stray_lock = iso_parent / f"66666-1-feedface{_AGY_ISO_LOCK_SUFFIX}"
            stray_lock.write_text("", encoding="utf-8")

            # 2. Non-matching directory names & symlinked top-level dir MUST be untouched
            non_matching = iso_parent / "custom_keep"
            non_matching.mkdir()
            (non_matching / "keep.txt").write_text("ok", encoding="utf-8")
            bad_zero_pid = iso_parent / "0-1-deadbeef"
            bad_zero_pid.mkdir()
            symlink_top = iso_parent / "88888-2-cafebabe"
            if symlinks_created:
                os.symlink(str(outside_dir), str(symlink_top))

            # 3. Start ref1 (allocates exclusive dir + acquires sibling <id>.lock + cleans unlocked orphans)
            ref1 = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            ref2 = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref1.refine("实例一首句", session_key="sess-inst-1")
                self.assertEqual(r1.used_fallback, "")
                iso1 = ref1._iso_root
                self.assertIsNotNone(iso1)
                assert iso1 is not None
                self.assertTrue(_AGY_ISO_DIR_RE.fullmatch(iso1.name))
                iso1_lock = iso_parent / f"{iso1.name}{_AGY_ISO_LOCK_SUFFIX}"
                self.assertTrue(iso1_lock.is_file())
                self.assertFalse((iso1 / _AGY_ISO_LEGACY_LOCK_NAME).exists())
                self.assertTrue((iso_parent / _AGY_ISO_MGR_LOCK_NAME).is_file())
                if os.name != "nt":
                    assert_private_file_mode(self, iso1_lock)
                    assert_private_file_mode(self, iso_parent / _AGY_ISO_MGR_LOCK_NAME)
                # Dead orphans (sibling lock, legacy internal lock, stray lock) reclaimed; outside & non-matching survived!
                self.assertFalse(orphan_dir.exists())
                self.assertFalse(orphan_sib_lock.exists())
                self.assertFalse(legacy_orphan_dir.exists())
                self.assertFalse(stray_lock.exists())
                self.assertEqual(outside_secret.read_text(encoding="utf-8"), "MUST_SURVIVE")
                self.assertTrue((non_matching / "keep.txt").is_file())
                self.assertTrue(bad_zero_pid.is_dir())
                if symlinks_created:
                    self.assertTrue(os.path.islink(symlink_top))

                # 4. Concurrent live ref2 allocates a DIFFERENT dir and skips ref1's locked dir
                r2 = ref2.refine("实例二首句", session_key="sess-inst-2")
                self.assertEqual(r2.used_fallback, "")
                iso2 = ref2._iso_root
                self.assertIsNotNone(iso2)
                assert iso2 is not None
                self.assertNotEqual(iso1, iso2)
                self.assertTrue(iso1.is_dir())
                self.assertTrue((iso1 / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db").is_file())

                # 5. probe_ping() on live ref1 runs in an EPHEMERAL sibling dir (never shares iso1) and deletes it on return
                before_dirs = set(iso_parent.iterdir())
                st_ping, _, _ = ref1.probe_ping()
                self.assertEqual(st_ping, "OK")
                after_dirs = set(iso_parent.iterdir())
                self.assertEqual(before_dirs, after_dirs)
                spawns = [e for e in _read_jsonl(log_file) if e.get("event") == "spawn"]
                self.assertEqual(len(spawns), 3)
                gemini_dirs = [
                    sp["argv"][sp["argv"].index("--gemini-dir") + 1]
                    for sp in spawns
                ]
                self.assertEqual(len(set(gemini_dirs)), 3, f"expected 3 distinct --gemini-dir values: {gemini_dirs!r}")
                self.assertFalse(Path(gemini_dirs[2]).exists())
            finally:
                ref1.close()
                ref2.close()

            self.assertFalse(iso1.exists())
            self.assertFalse((iso_parent / f"{iso1.name}{_AGY_ISO_LOCK_SUFFIX}").exists())
            self.assertFalse(iso2.exists())
            self.assertFalse((iso_parent / f"{iso2.name}{_AGY_ISO_LOCK_SUFFIX}").exists())
            self.assertEqual(outside_secret.read_text(encoding="utf-8"), "MUST_SURVIVE")

            # Direct helper edge cases: non-existent/non-dir iso_parent returns 0
            self.assertEqual(_cleanup_orphan_iso_dirs(root / "missing-iso", self_dir_name="x"), 0)
            self.assertEqual(_cleanup_orphan_iso_dirs(outside_secret, self_dir_name="x"), 0)

    def test_phase1_spawn_flags_umask_and_dbus_env_keep(self) -> None:
        """Exact isolated CLI flags, DBUS_SESSION_BUS_ADDRESS retention, and POSIX umask=0o077 + pass_fds vs Windows strip."""
        self.assertIn("DBUS_SESSION_BUS_ADDRESS", _AGY_ENV_KEEP)
        child_env = _agy_child_env(
            {
                "HOME": "/tmp/h",
                "PATH": "/usr/bin",
                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
                "OPENAI_API_KEY": "sk-strip",
                "CODEX_API_KEY": "ck-strip",
                "BASH_ENV": "/tmp/bad.sh",
            }
        )
        self.assertEqual(child_env.get("DBUS_SESSION_BUS_ADDRESS"), "unix:path=/run/user/1000/bus")
        self.assertNotIn("OPENAI_API_KEY", child_env)
        self.assertNotIn("CODEX_API_KEY", child_env)
        self.assertNotIn("BASH_ENV", child_env)

        # Verify spawn_process_tree forwards umask=0o077 & pass_fds on POSIX and omits both on Windows
        captured_posix: dict[str, object] = {}
        captured_win: dict[str, object] = {}

        class _StubProc:
            pid = 424242

            def poll(self) -> int:
                return 0

        def _fake_popen_posix(cmd, **kw):
            captured_posix.update(kw)
            return _StubProc()

        def _fake_popen_win(cmd, **kw):
            captured_win.update(kw)
            return _StubProc()

        with patch("agent_voice_input._os_compat.is_windows", return_value=False):
            _os_compat.spawn_process_tree(
                ["agy", "acp"], popen_fn=_fake_popen_posix, umask=0o077, pass_fds=(17,)
            )
        self.assertEqual(captured_posix.get("umask"), 0o077)
        self.assertEqual(captured_posix.get("pass_fds"), (17,))
        self.assertTrue(captured_posix.get("start_new_session"))

        class _StubJob:
            def assign_process(self, _proc: object) -> tuple[bool, str]:
                return True, ""

            def close(self) -> None:
                pass

        with (
            patch("agent_voice_input._os_compat.is_windows", return_value=True),
            patch(
                "agent_voice_input._os_compat.Win32JobObject.create_kill_on_close",
                return_value=_StubJob(),
            ),
        ):
            _os_compat.spawn_process_tree(
                ["agy", "acp"], popen_fn=_fake_popen_win, umask=0o077, pass_fds=(17,)
            )
        self.assertNotIn("umask", captured_win)
        self.assertNotIn("pass_fds", captured_win)
        self.assertNotIn("start_new_session", captured_win)

        # Real end-to-end spawn verifies --disable-telemetry, abs --gemini-dir, rel --app-data-dir avi-iso,
        # and on POSIX verifies child-created files have 0o077 masked out.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res = ref.refine("参数与掩码测试", session_key="sess-flags")
                self.assertEqual(res.used_fallback, "")
                iso_root = ref._iso_root
                self.assertIsNotNone(iso_root)
                assert iso_root is not None
                if os.name != "nt":
                    db_path = iso_root / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db"
                    self.assertTrue(db_path.is_file())
                    self.assertEqual(stat.S_IMODE(os.lstat(db_path).st_mode) & 0o077, 0)
            finally:
                ref.close()

            spawns = [e for e in _read_jsonl(log_file) if e.get("event") == "spawn"]
            self.assertEqual(len(spawns), 1)
            argv = spawns[0]["argv"]
            self.assertIn("--disable-telemetry", argv)
            self.assertEqual(argv[argv.index("--app-data-dir") + 1], _AGY_ISO_APP_DIR_NAME)
            self.assertFalse(os.path.isabs(argv[argv.index("--app-data-dir") + 1]))
            self.assertTrue(os.path.isabs(argv[argv.index("--gemini-dir") + 1]))
            self.assertIn("DBUS_SESSION_BUS_ADDRESS", spawns[0]["env_keys"])

    def test_phase1_posix_oauth_token_symlink_and_55m_atomic_refresh(self) -> None:
        """POSIX single-file OAuth token symlink, validation rejections, and 55m atomic rename cleanup via production evict/close."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt_dir, _, env = self._setup_fake_env(td)
            primary_dir = root / ".gemini" / "antigravity-cli"
            primary_dir.mkdir(parents=True)
            primary_tok = primary_dir / _AGY_OAUTH_TOKEN_NAME
            primary_tok.write_text("primary-token-v1-secret", encoding="utf-8")
            if os.name != "nt":
                os.chmod(primary_tok, 0o600)

            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                # 1. Windows (current_posix_uid() is None): skips token symlink completely
                with patch("agent_voice_input._os_compat.current_posix_uid", return_value=None):
                    self.assertIsNone(ref._resolve_primary_oauth_token_path())
                    self.assertFalse(ref._ensure_posix_oauth_token_symlink(root / "unused_app"))

                if os.name != "nt":
                    # 2. Non-compliant primary token checks (open perms 0644, foreign owner)
                    os.chmod(primary_tok, 0o644)
                    with self.assertLogs("agent_voice_input.refiner_agy", level="WARNING"):
                        self.assertIsNone(ref._resolve_primary_oauth_token_path())
                    os.chmod(primary_tok, 0o600)

                    with (
                        patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=False),
                        self.assertLogs("agent_voice_input.refiner_agy", level="WARNING"),
                    ):
                        self.assertIsNone(ref._resolve_primary_oauth_token_path())

                    # Compliant 0600 regular file -> Turn 1 creates single-file symlink in <iso_app>
                    r1 = ref.refine("首轮鉴权测试", session_key="sess-tok")
                    self.assertEqual(r1.used_fallback, "")
                    iso_app = ref._get_iso_app_dir()
                    self.assertIsNotNone(iso_app)
                    assert iso_app is not None
                    iso_tok = iso_app / _AGY_OAUTH_TOKEN_NAME
                    self.assertTrue(os.path.islink(iso_tok))
                    self.assertEqual(os.readlink(iso_tok), str(primary_tok))

                    # 3. Simulate 55m atomic rename refresh replacing symlink with regular 0600 file
                    tmp_refresh = iso_app / ".tok.refresh.tmp"
                    tmp_refresh.write_text("refreshed-55m-token-copy", encoding="utf-8")
                    os.chmod(tmp_refresh, 0o600)
                    os.replace(tmp_refresh, iso_tok)
                    self.assertFalse(os.path.islink(iso_tok))
                    self.assertTrue(iso_tok.is_file())
                    # Host primary file MUST be completely untouched
                    self.assertEqual(primary_tok.read_text(encoding="utf-8"), "primary-token-v1-secret")

                    # Live instance is NOT blocked by atomic rename replacement
                    r2 = ref.refine("刷新后热续轮", session_key="sess-tok")
                    self.assertEqual(r2.used_fallback, "")

                    # Production eviction stops worker first, then runs cold cleanup (removes isolated 0600 copy & logs redacted INFO)
                    with self.assertLogs("agent_voice_input.refiner_agy", level="INFO") as cm_cold:
                        self.assertEqual(ref.evict_connections(), 1)
                        self.assertTrue(ref._wait_bg_stop_threads(timeout_sec=5.0))
                    self.assertFalse(ref._cold_clean_pending)
                    self.assertFalse(iso_tok.exists() or os.path.islink(iso_tok))
                    self.assertEqual(primary_tok.read_text(encoding="utf-8"), "primary-token-v1-secret")
                    joined_logs = "\n".join(cm_cold.output)
                    self.assertIn("isolated oauth token copy removed during cold cleanup", joined_logs)
                    self.assertNotIn("refreshed-55m-token-copy", joined_logs)
                    self.assertNotIn("primary-token-v1-secret", joined_logs)

                    # Next spawn recreates symlink cleanly
                    r3 = ref.refine("重启重建软链", session_key="sess-tok")
                    self.assertEqual(r3.used_fallback, "")
                    self.assertTrue(os.path.islink(iso_tok))
                    self.assertEqual(os.readlink(iso_tok), str(primary_tok))

                    # Replace again via atomic rename before close() -> close() unlinks copy & leaves host file untouched
                    tmp_refresh2 = iso_app / ".tok.refresh2.tmp"
                    tmp_refresh2.write_text("refreshed-before-close", encoding="utf-8")
                    os.chmod(tmp_refresh2, 0o600)
                    os.replace(tmp_refresh2, iso_tok)
                    with self.assertLogs("agent_voice_input.refiner_agy", level="INFO") as cm_close:
                        ref.close()
                    self.assertEqual(primary_tok.read_text(encoding="utf-8"), "primary-token-v1-secret")
                    self.assertIn("isolated oauth token copy removed during close", "\n".join(cm_close.output))
                    self.assertNotIn("refreshed-before-close", "\n".join(cm_close.output))
                else:
                    # Windows branch: exercise simulated POSIX token symlink + atomic refresh cleanup via mocks
                    fake_app = root / "sim_app"
                    fake_app.mkdir()
                    fake_st = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 1000, 1000, 20, 0, 0, 0))
                    symlinks: list[tuple[str, str]] = []
                    with (
                        patch("agent_voice_input._os_compat.current_posix_uid", return_value=1000),
                        patch("agent_voice_input.refiner_agy.os.lstat", side_effect=[fake_st, FileNotFoundError()]),
                        patch("agent_voice_input._os_compat.is_reparse_link", return_value=False),
                        patch("agent_voice_input._os_compat.is_owned_by_current_user", return_value=True),
                        patch("agent_voice_input.refiner_agy.os.symlink", side_effect=lambda s, d: symlinks.append((s, d))),
                    ):
                        self.assertTrue(ref._ensure_posix_oauth_token_symlink(fake_app))
                    self.assertEqual(symlinks, [(str(primary_tok), str(fake_app / _AGY_OAUTH_TOKEN_NAME))])
                    # Regular file in isolated dir is removed during cold cleanup without touching primary
                    iso_copy = fake_app / _AGY_OAUTH_TOKEN_NAME
                    iso_copy.write_text("refreshed-copy", encoding="utf-8")
                    with self.assertLogs("agent_voice_input.refiner_agy", level="INFO"):
                        _cold_clean_iso_app_dir(fake_app)
                    self.assertFalse(iso_copy.exists())
                    self.assertEqual(primary_tok.read_text(encoding="utf-8"), "primary-token-v1-secret")
            finally:
                ref.close()

    def test_phase1_old_agy_fail_closed_auth_error_and_hud_upgrade(self) -> None:
        """Legacy agy unknown-flag errors fail closed (0 retries, never fall back to host ~/.gemini), -32000 auth fails closed, HUD classifies."""
        self.assertTrue(_agy_is_unsupported_iso_flags_stderr("Error: unknown flag: --gemini-dir"))
        self.assertTrue(_agy_is_unsupported_iso_flags_stderr("flag provided but not defined: -app-data-dir"))
        self.assertTrue(_agy_is_unsupported_iso_flags_stderr("error: unknown option '--disable-telemetry'"))
        self.assertFalse(_agy_is_unsupported_iso_flags_stderr("Error: unknown flag: --unrelated"))
        self.assertFalse(_agy_is_unsupported_iso_flags_stderr(""))

        for scen in ("old_agy_unknown_flag", "old_agy_unknown_flag_app_data"):
            with self.subTest(scenario=scen), tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario=scen)
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    res = ref.refine("老版本拦截测试", session_key="sess-old-agy")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertEqual(res.retries, 0)
                    self.assertIn("agy >= 1.6.7", res.warning)
                    # Must never retry or silently fall back without --gemini-dir
                    spawns = [e for e in _read_jsonl(log_file) if e.get("event") == "spawn"]
                    self.assertEqual(len(spawns), 1)
                    self.assertIn("--gemini-dir", spawns[0]["argv"])
                    self.assertEqual(
                        hud.format_refiner_fallback_hud_text(res.warning, lang="zh"),
                        "⚠ 已贴原文(需升级 agy CLI)",
                    )
                    self.assertEqual(
                        hud.format_refiner_fallback_hud_text(res.warning, lang="en"),
                        "⚠ Raw pasted (upgrade agy CLI)",
                    )
                    st_ping, _, msg_ping = ref.probe_ping()
                    self.assertEqual(st_ping, "FAIL")
                    self.assertIn("agy >= 1.6.7", msg_ping)
                finally:
                    ref.close()

        # Fast-exit BrokenPipeError race during initialize write still classifies old-agy unknown-flag stderr as non-retryable config.
        # Deterministically wait for child stderr EOF before injecting BrokenPipeError (mirrors real fast exit without 300ms CI flake).
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="old_agy_unknown_flag")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            orig_write = os.write

            def _fail_on_init_rpc(fd: int, buf: bytes | memoryview) -> int:
                if b'"initialize"' in bytes(buf):
                    w = ref._worker
                    if w is not None:
                        w.t_err.join(timeout=5.0)
                    raise BrokenPipeError("fast exit on flag parse")
                return orig_write(fd, buf)

            try:
                with patch("agent_voice_input.refiner_agy.os.write", side_effect=_fail_on_init_rpc):
                    res_bp = ref.refine("快速退出断管竞态", session_key="sess-old-bp")
                self.assertEqual(res_bp.used_fallback, "asr_draft")
                self.assertEqual(res_bp.retries, 0)
                self.assertIn("agy >= 1.6.7", res_bp.warning)
                self.assertEqual(len([e for e in _read_jsonl(log_file) if e.get("event") == "spawn"]), 1)
            finally:
                ref.close()

        # -32000 authentication required fails closed with source="auth" & 0 retries
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="auth_required_32000")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                res_auth = ref.refine("未登录拦截测试", session_key="sess-auth-32000")
                self.assertEqual(res_auth.used_fallback, "asr_draft")
                self.assertEqual(res_auth.retries, 0)
                self.assertIn("agy authentication required", res_auth.warning)
                self.assertIn("agy login", res_auth.warning)
                self.assertEqual(len([e for e in _read_jsonl(log_file) if e.get("event") == "spawn"]), 1)
                self.assertIn(
                    "鉴权失败",
                    hud.format_refiner_fallback_hud_text(res_auth.warning, lang="zh"),
                )
            finally:
                ref.close()

    def test_phase1_hot_clean_cold_clean_and_close_storage_lifecycle(self) -> None:
        """Hot cleanup (session/close gated, SID validation, active/media_cas protection), cold cleanup, and close() destruction."""
        # SID validation rejects traversal / separators / dots / empty / trailing newline / spaces
        self.assertTrue(_agy_is_safe_session_id("11111111-2222-3333-4444-000000000001"))
        self.assertTrue(_agy_is_safe_session_id("abc_123-XYZ"))
        for bad_sid in (
            "",
            "..",
            "../escape",
            "a/b",
            "a\\b",
            ".hidden",
            "foo.bar",
            "sid-1\n",
            " sid-1",
            "sid-1 ",
            "a" * 129,
        ):
            self.assertFalse(_agy_is_safe_session_id(bad_sid), repr(bad_sid))

        self.assertTrue(_agy_supports_session_close({"agentCapabilities": {"sessionCapabilities": {"close": {}}}}))
        self.assertTrue(_agy_supports_session_close({"agentCapabilities": {"sessionCapabilities": {"close": True}}}))
        self.assertTrue(_agy_supports_session_close({"agentCapabilities": {"session_capabilities": {"close": {}}}}))
        self.assertFalse(_agy_supports_session_close({"agentCapabilities": {"sessionCapabilities": {"close": False}}}))
        self.assertFalse(_agy_supports_session_close({"agentCapabilities": {"sessionCapabilities": {"close": None}}}))
        self.assertFalse(_agy_supports_session_close({"agentCapabilities": {"sessionCapabilities": {"close": "true"}}}))
        self.assertFalse(_agy_supports_session_close({"agentCapabilities": {"sessionCapabilities": {"resume": {}}}}))
        self.assertFalse(_agy_supports_session_close({}))

        # 1. End-to-end hot cleanup on rotation + stateless general turn, preserving active SID & media_cas & summaries DB
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt_dir, log_file, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            outside_target = root / "outside_hot_guard.txt"
            outside_target.write_text("KEEP_ME", encoding="utf-8")

            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", session_max_turns=1, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("第一轮建立会话", session_key="sess-hc", fallback_context="ctx-1")
                self.assertEqual(r1.used_fallback, "")
                sid1 = ref._threads[("sess-hc", "agent")].conversation_id
                iso_root = ref._iso_root
                iso_app = ref._get_iso_app_dir()
                self.assertIsNotNone(iso_root)
                self.assertIsNotNone(iso_app)
                assert iso_root is not None and iso_app is not None

                # Confirm sid1 files exist on disk
                self.assertTrue((iso_app / "brain" / sid1).is_dir())
                self.assertTrue((iso_app / "conversations" / f"{sid1}.pb").is_file())
                self.assertTrue((iso_app / "annotations" / f"{sid1}.pbtxt").is_file())
                self.assertTrue((iso_app / "presence" / f"{sid1}.json").is_file())
                self.assertTrue((iso_app / "media_cas" / "shared_blob").is_file())
                self.assertTrue((iso_app / "conversation_summaries.db").is_file())

                # Plant symlink inside brain/<sid1> pointing outside (must never follow!)
                try:
                    os.symlink(str(outside_target), str(iso_app / "brain" / sid1 / "link_outside"))
                except OSError:
                    pass

                # Turn 2 hits session_max_turns=1 -> creates sid2, closes & hot-cleans sid1
                r2 = ref.refine("第二轮轮转热清理", session_key="sess-hc", fallback_context="ctx-1")
                self.assertEqual(r2.used_fallback, "")
                sid2 = ref._threads[("sess-hc", "agent")].conversation_id
                self.assertNotEqual(sid2, sid1)

                # sid1 per-session artifacts MUST be gone; outside target, sid2, media_cas, summaries DB MUST survive
                self.assertFalse((iso_app / "brain" / sid1).exists())
                self.assertFalse((iso_app / "conversations" / f"{sid1}.pb").exists())
                self.assertFalse((iso_app / "annotations" / f"{sid1}.pbtxt").exists())
                self.assertFalse((iso_app / "presence" / f"{sid1}.json").exists())
                self.assertEqual(outside_target.read_text(encoding="utf-8"), "KEEP_ME")
                self.assertTrue((iso_app / "brain" / sid2).is_dir())
                self.assertTrue((iso_app / "conversations" / f"{sid2}.pb").is_file())
                self.assertTrue((iso_app / "media_cas" / "shared_blob").is_file())
                self.assertTrue((iso_app / "conversation_summaries.db").is_file())

                # Active SID protection: queueing active sid2 into _retired_sids MUST NOT close or delete sid2
                ref._queue_retired_sid(sid2)
                assert ref._worker is not None
                self.assertTrue(ref._drain_retired_sessions_on_worker(ref._worker))
                self.assertTrue((iso_app / "brain" / sid2).is_dir())
                self.assertTrue((iso_app / "conversations" / f"{sid2}.pb").is_file())

                # Stateless general turn hot-closes & hot-cleans its ephemeral session immediately
                rg = ref.refine("无状态通用一句", mode="general")
                self.assertEqual(rg.used_fallback, "")
                rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                closed_sids = [e["params"]["sessionId"] for e in rpcs if e["method"] == "session/close"]
                self.assertIn(sid1, closed_sids)
                self.assertNotIn(sid2, closed_sids)
                self.assertEqual(len(closed_sids), 2)
                sid_g = [s for s in closed_sids if s != sid1][0]
                self.assertFalse((iso_app / "brain" / sid_g).exists())
                self.assertFalse((iso_app / "conversations" / f"{sid_g}.pb").exists())
                self.assertTrue((iso_app / "brain" / sid2).is_dir())

                # Path-traversal SID & simulated Windows PermissionError in _hot_clean_session_files
                self.assertEqual(_hot_clean_session_files(iso_app, "../outside_hot_guard.txt"), 0)
                self.assertEqual(outside_target.read_text(encoding="utf-8"), "KEEP_ME")
                dummy_sid = "win-perm-err-sid-1"
                (iso_app / "conversations" / f"{dummy_sid}.pb").write_bytes(b"locked")
                with patch(
                    "agent_voice_input._os_compat.os.unlink",
                    side_effect=PermissionError("win sharing violation"),
                ):
                    skipped = _hot_clean_session_files(iso_app, dummy_sid)
                self.assertGreaterEqual(skipped, 1)

                # Production cold cleanup via evict_connections() wipes all session/media_cas/db dirs & clears _threads CIDs
                # WITHOUT manual test-side helper calls, while keeping iso_root + sibling <id>.lock intact for next spawn.
                self.assertEqual(ref.evict_connections(), 1)
                self.assertTrue(ref._wait_bg_stop_threads(timeout_sec=5.0))
                self.assertFalse(ref._cold_clean_pending)
                self.assertEqual(ref._threads[("sess-hc", "agent")].conversation_id, "")
                self.assertTrue(iso_root.is_dir())
                self.assertTrue((iso_root.parent / f"{iso_root.name}{_AGY_ISO_LOCK_SUFFIX}").is_file())
                for wiped in (
                    "brain",
                    "conversations",
                    "annotations",
                    "implicit",
                    "crashes",
                    "log",
                    "presence",
                    "media_cas",
                    "conversation_summaries.db",
                    "conversation_summaries.db-wal",
                ):
                    self.assertFalse((iso_app / wiped).exists(), f"expected {wiped} wiped in cold cleanup")
            finally:
                ref.close()
            self.assertFalse(iso_root.exists())
            self.assertFalse((iso_root.parent / f"{iso_root.name}{_AGY_ISO_LOCK_SUFFIX}").exists())

        # 2. session/close failure or missing/false close capability skips hot file deletion cleanly (deferred to cold cleanup)
        for scen in ("session_close_error", "no_close_capability", "close_cap_false"):
            with self.subTest(scenario=scen), tempfile.TemporaryDirectory() as td:
                rt_dir, log_file, env = self._setup_fake_env(td, scenario=scen)
                env["AGY_TEST_WRITE_STORAGE"] = "1"
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", session_max_turns=1, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    r1 = ref.refine("首句", session_key="sess-noclose")
                    self.assertEqual(r1.used_fallback, "")
                    sid1 = ref._threads[("sess-noclose", "agent")].conversation_id
                    iso_app = ref._get_iso_app_dir()
                    assert iso_app is not None
                    r2 = ref.refine("次句轮转", session_key="sess-noclose")
                    self.assertEqual(r2.used_fallback, "")
                    # Worker stays healthy on clean error / unsupported close; sid1 files deferred to cold cleanup
                    self.assertIsNotNone(ref._worker)
                    self.assertTrue((iso_app / "brain" / sid1).is_dir())
                    self.assertTrue((iso_app / "conversations" / f"{sid1}.pb").is_file())
                    if scen in ("no_close_capability", "close_cap_false"):
                        rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                        self.assertFalse(any(e["method"] == "session/close" for e in rpcs))
                finally:
                    ref.close()

    def test_phase1_os_compat_nofollow_and_umask_helpers(self) -> None:
        """Direct branch coverage for _os_compat no-follow deletion, real symlink/junction parent guards (P1-5)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Non-existent paths are clean no-ops
            self.assertFalse(_os_compat.safe_unlink_nofollow(root / "missing.txt"))
            self.assertTrue(_os_compat.safe_rmtree_nofollow(root / "missing_dir"))
            self.assertTrue(_os_compat.remove_dir_contents_nofollow(root / "missing_dir"))

            # Regular file & nested directory deletion with skip_names
            work = root / "work"
            (work / "sub" / "deep").mkdir(parents=True)
            (work / "sub" / "deep" / "a.txt").write_text("a", encoding="utf-8")
            (work / ".lock").write_text("", encoding="utf-8")
            self.assertTrue(_os_compat.remove_dir_contents_nofollow(work, skip_names=(".lock",)))
            self.assertFalse((work / "sub").exists())
            self.assertTrue((work / ".lock").is_file())
            self.assertTrue(_os_compat.safe_rmtree_nofollow(work))
            self.assertFalse(work.exists())

            # P1-5 real POSIX directory symlinks: neither _cold_clean_iso_app_dir nor _destroy_iso_dir
            # follows a symlinked avi-iso/ or iso_root/ to delete an external antigravity-oauth-token.
            if os.name != "nt":
                outside_tok_dir = root / "outside_tok_target"
                outside_tok_dir.mkdir()
                outside_tok = outside_tok_dir / _AGY_OAUTH_TOKEN_NAME
                outside_tok.write_text("EXTERNAL_TOKEN_MUST_SURVIVE", encoding="utf-8")

                # Case A: iso_root/avi-iso is a real symlink to outside_tok_dir
                iso_a = root / "iso_a"
                iso_a.mkdir()
                os.symlink(str(outside_tok_dir), str(iso_a / _AGY_ISO_APP_DIR_NAME))
                _cold_clean_iso_app_dir(iso_a / _AGY_ISO_APP_DIR_NAME)
                self.assertTrue(outside_tok.is_file())
                _destroy_iso_dir(iso_a, None, context="close")
                self.assertFalse(iso_a.exists())
                self.assertEqual(outside_tok.read_text(encoding="utf-8"), "EXTERNAL_TOKEN_MUST_SURVIVE")

                # Case B: iso_root itself is a real symlink to a dir containing avi-iso/antigravity-oauth-token + brain/
                outside_root = root / "outside_root_target"
                (outside_root / _AGY_ISO_APP_DIR_NAME / "brain").mkdir(parents=True)
                outside_nested_tok = outside_root / _AGY_ISO_APP_DIR_NAME / _AGY_OAUTH_TOKEN_NAME
                outside_nested_tok.write_text("NESTED_EXTERNAL_SURVIVE", encoding="utf-8")
                outside_brain_file = outside_root / _AGY_ISO_APP_DIR_NAME / "brain" / "keep.txt"
                outside_brain_file.write_text("BRAIN_SURVIVE", encoding="utf-8")
                iso_b_link = root / "iso_b_link"
                os.symlink(str(outside_root), str(iso_b_link))
                # P2-3: _cold_clean_iso_app_dir checks BOTH iso_root (parent) and avi-iso before touching anything
                _cold_clean_iso_app_dir(iso_b_link / _AGY_ISO_APP_DIR_NAME)
                self.assertEqual(outside_nested_tok.read_text(encoding="utf-8"), "NESTED_EXTERNAL_SURVIVE")
                self.assertEqual(outside_brain_file.read_text(encoding="utf-8"), "BRAIN_SURVIVE")
                _destroy_iso_dir(iso_b_link, None, context="close")
                self.assertFalse(os.path.lexists(iso_b_link))
                self.assertEqual(outside_nested_tok.read_text(encoding="utf-8"), "NESTED_EXTERNAL_SURVIVE")
                self.assertEqual(outside_brain_file.read_text(encoding="utf-8"), "BRAIN_SURVIVE")

            # P1-5: _remove_isolated_oauth_token does NOT log removal when unlink fails with PermissionError
            perm_app = root / "perm_app"
            perm_app.mkdir()
            perm_tok = perm_app / _AGY_OAUTH_TOKEN_NAME
            perm_tok.write_text("locked-tok", encoding="utf-8")
            with (
                patch(
                    "agent_voice_input.refiner_agy._os_compat.safe_unlink_nofollow",
                    side_effect=PermissionError("locked"),
                ),
                self.assertNoLogs("agent_voice_input.refiner_agy", level="INFO"),
            ):
                _remove_isolated_oauth_token(perm_app, context="close")
            self.assertTrue(perm_tok.is_file())

            # P1-5 + Windows junction simulation: junction at iso_win/avi-iso containing antigravity-oauth-token
            # is detected via st_reparse_tag=IO_REPARSE_TAG_MOUNT_POINT; _destroy_iso_dir removes ONLY the junction
            # via os.rmdir without entering it or unlinking its child token!
            iso_win = root / "iso_win"
            junction_app = iso_win / _AGY_ISO_APP_DIR_NAME
            junction_app.mkdir(parents=True)
            child_inside = junction_app / _AGY_OAUTH_TOKEN_NAME
            child_inside.write_text("SHOULD_NOT_BE_UNLINKED_THROUGH_JUNCTION", encoding="utf-8")
            mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            real_lstat = os.lstat
            rmdir_calls: list[Path] = []
            unlink_calls: list[Path] = []

            class _FakeJunctionStat:
                def __init__(self, base: os.stat_result) -> None:
                    self.st_mode = base.st_mode
                    self.st_reparse_tag = mount_tag
                    self.st_file_attributes = reparse_flag

            def _fake_lstat(p):
                st = real_lstat(p)
                if os.path.abspath(str(p)) == os.path.abspath(str(junction_app)):
                    return _FakeJunctionStat(st)
                return st

            def _fake_rmdir(p):
                rmdir_calls.append(Path(p))
                if os.path.abspath(str(p)) == os.path.abspath(str(junction_app)):
                    # Windows os.rmdir removes a non-empty junction atomically without touching its target.
                    return None
                return None

            def _fake_unlink(p):
                unlink_calls.append(Path(p))
                raise AssertionError(f"must never unlink inside junction: {p}")

            with (
                patch("agent_voice_input._os_compat.is_windows", return_value=True),
                patch("agent_voice_input._os_compat.os.lstat", side_effect=_fake_lstat),
                patch("agent_voice_input.refiner_agy.os.lstat", side_effect=_fake_lstat),
                patch("agent_voice_input._os_compat.os.rmdir", side_effect=_fake_rmdir),
                patch("agent_voice_input._os_compat.os.unlink", side_effect=_fake_unlink),
            ):
                _destroy_iso_dir(iso_win, None, context="close")
            self.assertIn(junction_app, rmdir_calls)
            self.assertEqual(unlink_calls, [])
            self.assertEqual(
                child_inside.read_text(encoding="utf-8"),
                "SHOULD_NOT_BE_UNLINKED_THROUGH_JUNCTION",
            )

            # on_error callback & ignore_errors=False propagation
            err_target = root / "err_file.txt"
            err_target.write_text("x", encoding="utf-8")
            recorded: list[tuple[Path, str]] = []
            with patch("agent_voice_input._os_compat.os.unlink", side_effect=PermissionError("denied")):
                self.assertFalse(
                    _os_compat.safe_rmtree_nofollow(
                        err_target,
                        ignore_errors=True,
                        on_error=lambda p, exc: recorded.append((p, str(exc))),
                    )
                )
                self.assertEqual(len(recorded), 1)
                with self.assertRaises(PermissionError):
                    _os_compat.safe_rmtree_nofollow(err_target, ignore_errors=False)

            # release_and_unlink_file_lock (POSIX unlink-before-release vs Windows release-before-unlink) & inheritable_lock_fds
            order_win: list[str] = []
            win_lock_file = root / "win_order.lock"
            win_lock_file.write_text("", encoding="utf-8")

            class _FakeLock:
                def __init__(self, p: Path, fd: int = 19) -> None:
                    self.path = p
                    self._fd = fd

                def fileno(self) -> int:
                    if self._fd < 0:
                        raise ValueError("closed")
                    return self._fd

                def release(self) -> None:
                    order_win.append("release")

            fake_lk = _FakeLock(win_lock_file, fd=19)
            with patch("agent_voice_input._os_compat.is_windows", return_value=False):
                self.assertEqual(_os_compat.inheritable_lock_fds(fake_lk), (19,))  # type: ignore[arg-type]
                self.assertEqual(_os_compat.inheritable_lock_fds(_FakeLock(win_lock_file, fd=-1)), ())  # type: ignore[arg-type]
                self.assertEqual(_os_compat.inheritable_lock_fds(None), ())
            with patch("agent_voice_input._os_compat.is_windows", return_value=True):
                self.assertEqual(_os_compat.inheritable_lock_fds(fake_lk), ())  # type: ignore[arg-type]
                orig_unlink = os.unlink

                def _spy_win_unlink(p):
                    order_win.append("unlink")
                    return orig_unlink(p)

                with patch("agent_voice_input._os_compat.os.unlink", side_effect=_spy_win_unlink):
                    _os_compat.release_and_unlink_file_lock(fake_lk, unlink_lock=True)  # type: ignore[arg-type]
            self.assertEqual(order_win, ["release", "unlink"])
            self.assertFalse(win_lock_file.exists())

            keep_lock_file = root / "keep_order.lock"
            keep_lock_file.write_text("", encoding="utf-8")
            order_win.clear()
            _os_compat.release_and_unlink_file_lock(_FakeLock(keep_lock_file), unlink_lock=False)  # type: ignore[arg-type]
            self.assertEqual(order_win, ["release"])
            self.assertTrue(keep_lock_file.is_file())

    def test_r1_p0_1_concurrent_alloc_vs_orphan_scan_barrier(self) -> None:
        """P0-1: Barrier-synchronized concurrent allocation vs orphan scan never raises ConfigError or deletes live dir."""
        import subprocess as _sp

        with tempfile.TemporaryDirectory() as td:
            iso_parent = Path(td) / "iso"
            iso_parent.mkdir(mode=0o700)
            dead_orphan = iso_parent / "99991-1-aabbccdd"
            (dead_orphan / _AGY_ISO_APP_DIR_NAME).mkdir(parents=True)
            (iso_parent / f"99991-1-aabbccdd{_AGY_ISO_LOCK_SUFFIX}").write_text("", encoding="utf-8")

            # 1. Thread-barrier interleaving: creator acquires .iso_mgr.lock + <id>.lock and pauses
            #    right before mkdir(<id>); scanner starts concurrently and must wait on .iso_mgr.lock,
            #    then skip the creator's newly published <id>/ while reclaiming dead_orphan.
            entered_mkdir = threading.Event()
            release_mkdir = threading.Event()
            orig_ensure_dir = __import__("agent_voice_input.refiner_agy", fromlist=["ensure_secure_dir"]).ensure_secure_dir
            creator_res: list[tuple[Path, _zerokit_file_lock.FileLock]] = []
            creator_err: list[BaseException] = []
            scan_res: list[int] = []
            scan_err: list[BaseException] = []

            def _pausing_ensure_dir(p: Path) -> Path:
                if p.parent == iso_parent and _AGY_ISO_DIR_RE.fullmatch(p.name):
                    entered_mkdir.set()
                    release_mkdir.wait(timeout=5.0)
                return orig_ensure_dir(p)

            def _creator() -> None:
                try:
                    with patch("agent_voice_input.refiner_agy.ensure_secure_dir", side_effect=_pausing_ensure_dir):
                        creator_res.append(_allocate_iso_dir(iso_parent))
                except BaseException as exc:
                    creator_err.append(exc)

            scanner_waiting = threading.Event()
            scanner_acquired = threading.Event()
            orig_try_mgr = __import__(
                "agent_voice_input.refiner_agy", fromlist=["_try_acquire_iso_mgr_lock"]
            )._try_acquire_iso_mgr_lock

            def _spy_try_mgr(*args: Any, **kwargs: Any) -> Any:
                if entered_mkdir.is_set():
                    scanner_waiting.set()
                lk = orig_try_mgr(*args, **kwargs)
                if entered_mkdir.is_set() and lk is not None:
                    scanner_acquired.set()
                return lk

            def _scanner() -> None:
                try:
                    scan_res.append(
                        _cleanup_orphan_iso_dirs(iso_parent, self_dir_name="scanner", mgr_lock_timeout=5.0)
                    )
                except BaseException as exc:
                    scan_err.append(exc)

            with patch("agent_voice_input.refiner_agy._try_acquire_iso_mgr_lock", side_effect=_spy_try_mgr):
                t_create = threading.Thread(target=_creator)
                t_create.start()
                self.assertTrue(entered_mkdir.wait(timeout=5.0))
                t_scan = threading.Thread(target=_scanner)
                t_scan.start()
                self.assertTrue(scanner_waiting.wait(timeout=5.0))
                # Scanner MUST remain blocked on .iso_mgr.lock (cannot see half-created dir)
                self.assertFalse(scanner_acquired.wait(timeout=0.05))
                self.assertTrue(t_scan.is_alive())
                release_mkdir.set()
                self.assertTrue(scanner_acquired.wait(timeout=5.0))
                t_create.join(timeout=5.0)
                t_scan.join(timeout=5.0)

            self.assertEqual(creator_err, [])
            self.assertEqual(scan_err, [])
            self.assertEqual(len(creator_res), 1)
            iso_live, lock_live = creator_res[0]
            try:
                self.assertEqual(scan_res, [1])
                self.assertFalse(dead_orphan.exists())
                self.assertTrue(iso_live.is_dir())
                self.assertTrue((iso_parent / f"{iso_live.name}{_AGY_ISO_LOCK_SUFFIX}").is_file())

                # 2. Cross-process test: while parent holds .iso_mgr.lock, child non-blocking scan returns 0 immediately;
                #    once released, child reclaims a new dead orphan while leaving parent's live iso_live untouched.
                dead_orphan2 = iso_parent / "99992-2-11223344"
                (dead_orphan2 / _AGY_ISO_APP_DIR_NAME).mkdir(parents=True)
                child_code = (
                    "import sys; from pathlib import Path; "
                    f"sys.path.insert(0, {str(SRC_DIR)!r}); "
                    "from agent_voice_input.refiner_agy import _cleanup_orphan_iso_dirs; "
                    "print(_cleanup_orphan_iso_dirs(Path(sys.argv[1]), self_dir_name='child', mgr_lock_timeout=float(sys.argv[2])))"
                )
                mgr_held = _zerokit_file_lock.acquire(
                    iso_parent / _AGY_ISO_MGR_LOCK_NAME, blocking=True, timeout=5.0, mode=0o600
                )
                try:
                    p_skip = _sp.run(
                        [sys.executable, "-c", child_code, str(iso_parent), "0.0"],
                        capture_output=True,
                        text=True,
                        timeout=10.0,
                        check=True,
                    )
                    self.assertEqual(p_skip.stdout.strip(), "0")
                    self.assertTrue(dead_orphan2.is_dir())
                finally:
                    mgr_held.release()

                p_clean = _sp.run(
                    [sys.executable, "-c", child_code, str(iso_parent), "2.0"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=True,
                )
                self.assertEqual(p_clean.stdout.strip(), "1")
                self.assertFalse(dead_orphan2.exists())
                self.assertTrue(iso_live.is_dir())
                self.assertTrue((iso_parent / f"{iso_live.name}{_AGY_ISO_LOCK_SUFFIX}").is_file())
            finally:
                _destroy_iso_dir(iso_live, lock_live, context="close")
            self.assertFalse(iso_live.exists())
            self.assertFalse((iso_parent / f"{iso_live.name}{_AGY_ISO_LOCK_SUFFIX}").exists())

    def test_r1_p1_2_posix_pass_fds_protects_live_child_and_stop_timeout_detaches(self) -> None:
        """P1-2: POSIX inherited lock fd protects live child after parent detach; stop timeout detaches & allocates fresh iso dir."""
        # Part A (POSIX): real child process inherits <id>.lock fd via pass_fds; after parent detaches without LOCK_UN,
        # orphan scan gets LockBusyError and preserves live dir until the child actually exits.
        if os.name != "nt":
            with tempfile.TemporaryDirectory() as td:
                rt_dir, _, env = self._setup_fake_env(td)
                env["AGY_TEST_WRITE_STORAGE"] = "1"
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                detached_worker = None
                try:
                    r1 = ref.refine("子进程继承锁测试", session_key="sess-passfd")
                    self.assertEqual(r1.used_fallback, "")
                    iso_root = ref._iso_root
                    iso_lock = ref._iso_lock
                    detached_worker = ref._worker
                    self.assertIsNotNone(iso_root)
                    self.assertIsNotNone(iso_lock)
                    self.assertIsNotNone(detached_worker)
                    assert iso_root is not None and iso_lock is not None and detached_worker is not None
                    iso_parent = iso_root.parent
                    sib_lock_path = iso_parent / f"{iso_root.name}{_AGY_ISO_LOCK_SUFFIX}"

                    # Simulate parent crash/detach while child is still alive
                    ref._iso_root = None
                    ref._iso_lock = None
                    ref._worker = None
                    _os_compat.detach_file_lock_keep_child_flock(iso_lock)

                    # Orphan scan MUST skip live child's dir (LockBusyError via child's inherited fd)!
                    self.assertEqual(_cleanup_orphan_iso_dirs(iso_parent, self_dir_name="new-inst"), 0)
                    self.assertTrue(iso_root.is_dir())
                    self.assertTrue((iso_root / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db").is_file())
                    self.assertTrue(sib_lock_path.is_file())

                    # Once child exits, kernel drops flock and orphan scan reclaims both dir & lock
                    self.assertTrue(detached_worker.stop(fast=True))
                    detached_worker = None
                    self.assertEqual(_cleanup_orphan_iso_dirs(iso_parent, self_dir_name="new-inst"), 1)
                    self.assertFalse(iso_root.exists())
                    self.assertFalse(sib_lock_path.exists())
                finally:
                    if detached_worker is not None:
                        detached_worker.stop(fast=True)
                    ref.close()

        # Part B (All platforms): in-instance stop timeout (bg stop thread OR sync stop) NEVER cold-cleans/reuses old dir;
        # instead detaches old dir and allocates a fresh sibling dir on next spawn.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            stuck_gate = threading.Event()
            try:
                r1 = ref.refine("停止超时换目录首句", session_key="sess-stoptimeout")
                self.assertEqual(r1.used_fallback, "")
                iso1 = ref._iso_root
                self.assertIsNotNone(iso1)
                assert iso1 is not None
                sentinel1 = iso1 / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db"
                self.assertTrue(sentinel1.is_file())

                # Subcase 1: stuck background stop thread causes _wait_bg_stop_threads to return False -> detaches iso1 & allocates iso2
                self.assertEqual(ref.evict_connections(), 1)
                self.assertTrue(ref._wait_bg_stop_threads(timeout_sec=5.0))
                # Recreate marker to prove next spawn does NOT cold-clean iso1 when bg stop times out
                sentinel1.parent.mkdir(parents=True, exist_ok=True)
                sentinel1.write_bytes(b"alive-child-db")
                ref._cold_clean_pending = True

                stuck_th = threading.Thread(target=lambda: stuck_gate.wait(timeout=5.0), daemon=True)
                stuck_th.start()
                stuck_entry = _BgStopEntry(iso_root=iso1, thread=stuck_th)
                with ref._state_lock:
                    ref._bg_stop_entries.add(stuck_entry)
                try:
                    with patch.object(ref, "_wait_bg_stop_threads", return_value=False):
                        r2 = ref.refine("换新隔离目录次句", session_key="sess-stoptimeout")
                finally:
                    stuck_gate.set()
                    stuck_th.join(timeout=2.0)
                    with ref._state_lock:
                        ref._bg_stop_entries.discard(stuck_entry)

                self.assertEqual(r2.used_fallback, "")
                iso2 = ref._iso_root
                self.assertIsNotNone(iso2)
                assert iso2 is not None
                self.assertNotEqual(iso1, iso2)
                # Old iso1 MUST NOT have been cold-cleaned or deleted
                self.assertTrue(sentinel1.is_file())
                self.assertEqual(sentinel1.read_bytes(), b"alive-child-db")

                # Subcase 2: synchronous _discard_worker when stop returns False detaches iso2 and next spawn allocates iso3
                w2 = ref._worker
                self.assertIsNotNone(w2)
                assert w2 is not None
                sentinel2 = iso2 / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db"
                self.assertTrue(sentinel2.is_file())
                with patch.object(w2, "stop", return_value=False):
                    ref._discard_worker(w2, fast=True)
                self.assertIsNone(ref._iso_root)
                self.assertTrue(sentinel2.is_file())
                w2.stop(fast=True)

                r3 = ref.refine("再次换新隔离目录", session_key="sess-stoptimeout")
                self.assertEqual(r3.used_fallback, "")
                iso3 = ref._iso_root
                self.assertIsNotNone(iso3)
                assert iso3 is not None
                self.assertNotIn(iso3, (iso1, iso2))
            finally:
                ref.close()

    def test_r2_p1_1_async_evict_stop_outcome_barriers(self) -> None:
        """R2 P1-1: Barrier-controlled real evict_connections() interleavings with next turn, close(), inline fallback, and late iso1."""
        # 1. Next turn holds _worker_lock waiting for bg stop; bg stop() returns False
        #    -> old dir sentinel survives untouched (neither cold-cleaned nor destroyed), new worker gets fresh iso dir.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            real_w1_stop = None
            stop_entered = threading.Event()
            stop_release = threading.Event()
            wait_entered = threading.Event()
            try:
                r1 = ref.refine("交错未确认首句", session_key="sess-r2-b1")
                self.assertEqual(r1.used_fallback, "")
                w1 = ref._worker
                iso1 = ref._iso_root
                self.assertIsNotNone(w1)
                self.assertIsNotNone(iso1)
                assert w1 is not None and iso1 is not None
                sentinel1 = iso1 / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db"
                sentinel1.write_bytes(b"live-child-sentinel-b1")
                sib_lock1 = iso1.parent / f"{iso1.name}{_AGY_ISO_LOCK_SUFFIX}"
                self.assertTrue(sib_lock1.is_file())

                real_w1_stop = w1.stop

                def _gated_stop_false(*, fast: bool = False) -> bool:
                    stop_entered.set()
                    stop_release.wait(timeout=5.0)
                    return False

                orig_wait = ref._wait_bg_stop_threads

                def _spy_wait(*args, **kwargs) -> bool:
                    wait_entered.set()
                    return orig_wait(*args, **kwargs)

                t2_res: list[Any] = []
                t2_err: list[BaseException] = []

                def _run_turn2() -> None:
                    try:
                        t2_res.append(ref.refine("交错未确认次句", session_key="sess-r2-b1"))
                    except BaseException as exc:
                        t2_err.append(exc)

                with (
                    patch.object(w1, "stop", side_effect=_gated_stop_false),
                    patch.object(ref, "_wait_bg_stop_threads", side_effect=_spy_wait),
                ):
                    self.assertEqual(ref.evict_connections(), 1)
                    self.assertTrue(stop_entered.wait(timeout=5.0))
                    t2 = threading.Thread(target=_run_turn2, daemon=True)
                    t2.start()
                    self.assertTrue(wait_entered.wait(timeout=5.0))
                    # Turn 2 deterministically holds _worker_lock while waiting on the bg stop thread
                    self.assertFalse(ref._worker_lock.acquire(blocking=False))
                    stop_release.set()
                    t2.join(timeout=10.0)
                    self.assertFalse(t2.is_alive())

                self.assertEqual(t2_err, [])
                self.assertEqual(len(t2_res), 1)
                self.assertEqual(t2_res[0].used_fallback, "")
                iso2 = ref._iso_root
                self.assertIsNotNone(iso2)
                assert iso2 is not None
                self.assertNotEqual(iso2, iso1)
                # Old iso1 & sentinel & sibling lock MUST remain intact (detached, never cold-cleaned or destroyed)
                self.assertTrue(iso1.is_dir())
                self.assertTrue(sentinel1.is_file())
                self.assertEqual(sentinel1.read_bytes(), b"live-child-sentinel-b1")
                self.assertTrue(sib_lock1.is_file())
            finally:
                stop_release.set()
                if real_w1_stop is not None:
                    real_w1_stop(fast=True)
                ref.close()
            # Closing ref destroyed iso2 while leaving detached iso1 untouched
            self.assertFalse(iso2.exists())
            self.assertTrue(iso1.is_dir())
            self.assertTrue(sentinel1.is_file())

        # 2. close() sets _closed and waits on bg stop; bg stop() returns False
        #    -> close() ONLY detaches iso1 and does NOT destroy it.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            real_w1_stop = None
            stop_entered = threading.Event()
            stop_release = threading.Event()
            close_waiting = threading.Event()
            try:
                r1 = ref.refine("关闭交错未确认首句", session_key="sess-r2-b2")
                self.assertEqual(r1.used_fallback, "")
                w1 = ref._worker
                iso1 = ref._iso_root
                self.assertIsNotNone(w1)
                self.assertIsNotNone(iso1)
                assert w1 is not None and iso1 is not None
                sentinel1 = iso1 / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db"
                sentinel1.write_bytes(b"live-child-sentinel-b2")
                sib_lock1 = iso1.parent / f"{iso1.name}{_AGY_ISO_LOCK_SUFFIX}"

                real_w1_stop = w1.stop

                def _gated_stop_false_close(*, fast: bool = False) -> bool:
                    # Simulate worker removing itself from _active_procs while process tree stays alive
                    w1._on_stopped(w1.tree)
                    stop_entered.set()
                    stop_release.wait(timeout=5.0)
                    return False

                orig_wait = ref._wait_bg_stop_threads

                def _spy_wait_close(*args, **kwargs) -> bool:
                    close_waiting.set()
                    return orig_wait(*args, **kwargs)

                with (
                    patch.object(w1, "stop", side_effect=_gated_stop_false_close),
                    patch.object(ref, "_wait_bg_stop_threads", side_effect=_spy_wait_close),
                ):
                    self.assertEqual(ref.evict_connections(), 1)
                    self.assertTrue(stop_entered.wait(timeout=5.0))
                    t_close = threading.Thread(target=ref.close, daemon=True)
                    t_close.start()
                    self.assertTrue(close_waiting.wait(timeout=5.0))
                    self.assertTrue(ref._closed)
                    self.assertTrue(t_close.is_alive())
                    stop_release.set()
                    t_close.join(timeout=10.0)
                    self.assertFalse(t_close.is_alive())

                self.assertIsNone(ref._iso_root)
                self.assertIsNone(ref._iso_lock)
                self.assertEqual(len(ref._bg_stop_entries), 0)
                self.assertTrue(iso1.is_dir())
                self.assertTrue(sentinel1.is_file())
                self.assertEqual(sentinel1.read_bytes(), b"live-child-sentinel-b2")
                self.assertTrue(sib_lock1.is_file())
            finally:
                stop_release.set()
                if real_w1_stop is not None:
                    real_w1_stop(fast=True)
                ref.close()

        # 3. Same contention interleaving as (1), but bg stop() returns True
        #    -> next turn performs cold cleanup and reuses the exact same iso1 directory.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            stop_entered = threading.Event()
            stop_release = threading.Event()
            wait_entered = threading.Event()
            try:
                r1 = ref.refine("交错确认退出首句", session_key="sess-r2-b3")
                self.assertEqual(r1.used_fallback, "")
                w1 = ref._worker
                iso1 = ref._iso_root
                self.assertIsNotNone(w1)
                self.assertIsNotNone(iso1)
                assert w1 is not None and iso1 is not None
                stale_marker = iso1 / _AGY_ISO_APP_DIR_NAME / "log" / "stale_before_cold.txt"
                stale_marker.parent.mkdir(parents=True, exist_ok=True)
                stale_marker.write_text("MUST_BE_COLD_CLEANED", encoding="utf-8")

                real_w1_stop = w1.stop

                def _gated_stop_true(*, fast: bool = False) -> bool:
                    stop_entered.set()
                    stop_release.wait(timeout=5.0)
                    return real_w1_stop(fast=fast)

                orig_wait = ref._wait_bg_stop_threads

                def _spy_wait_true(*args, **kwargs) -> bool:
                    wait_entered.set()
                    return orig_wait(*args, **kwargs)

                t2_res: list[Any] = []
                t2_err: list[BaseException] = []

                def _run_turn2_true() -> None:
                    try:
                        t2_res.append(ref.refine("交错确认退出次句", session_key="sess-r2-b3"))
                    except BaseException as exc:
                        t2_err.append(exc)

                with (
                    patch.object(w1, "stop", side_effect=_gated_stop_true),
                    patch.object(ref, "_wait_bg_stop_threads", side_effect=_spy_wait_true),
                ):
                    self.assertEqual(ref.evict_connections(), 1)
                    self.assertTrue(stop_entered.wait(timeout=5.0))
                    t2 = threading.Thread(target=_run_turn2_true, daemon=True)
                    t2.start()
                    self.assertTrue(wait_entered.wait(timeout=5.0))
                    self.assertFalse(ref._worker_lock.acquire(blocking=False))
                    stop_release.set()
                    t2.join(timeout=10.0)
                    self.assertFalse(t2.is_alive())

                self.assertEqual(t2_err, [])
                self.assertEqual(len(t2_res), 1)
                self.assertEqual(t2_res[0].used_fallback, "")
                self.assertEqual(ref._iso_root, iso1)
                self.assertFalse(ref._cold_clean_pending)
                self.assertFalse(stale_marker.exists())
            finally:
                stop_release.set()
                ref.close()
            self.assertFalse(iso1.exists())

        # 4. Inline fallback when evict thread creation fails & stop() returns False:
        #    detaches iso1 immediately, clears _cold_clean_pending, preserves sentinel, and allocates iso2 on next turn.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            real_w1_stop = None
            try:
                r1 = ref.refine("同步回退未确认首句", session_key="sess-r2-inline")
                self.assertEqual(r1.used_fallback, "")
                w1 = ref._worker
                iso1 = ref._iso_root
                self.assertIsNotNone(w1)
                self.assertIsNotNone(iso1)
                assert w1 is not None and iso1 is not None
                sentinel1 = iso1 / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db"
                sentinel1.write_bytes(b"inline-fallback-sentinel")
                real_w1_stop = w1.stop

                orig_thread_start = threading.Thread.start

                def _fail_evict_thread(th_self: threading.Thread) -> None:
                    if th_self.name == "avi-agy-evict":
                        raise RuntimeError("simulated thread exhaustion")
                    return orig_thread_start(th_self)

                with (
                    patch.object(w1, "stop", return_value=False),
                    patch.object(threading.Thread, "start", new=_fail_evict_thread),
                ):
                    self.assertEqual(ref.evict_connections(), 1)

                self.assertIsNone(ref._iso_root)
                self.assertFalse(ref._cold_clean_pending)
                self.assertEqual(len(ref._bg_stop_entries), 0)
                self.assertTrue(sentinel1.is_file())
                self.assertEqual(sentinel1.read_bytes(), b"inline-fallback-sentinel")

                r2 = ref.refine("同步回退后分配新目录", session_key="sess-r2-inline")
                self.assertEqual(r2.used_fallback, "")
                iso2 = ref._iso_root
                self.assertIsNotNone(iso2)
                assert iso2 is not None
                self.assertNotEqual(iso2, iso1)
                self.assertTrue(sentinel1.is_file())
            finally:
                if real_w1_stop is not None:
                    real_w1_stop(fast=True)
                ref.close()

        # 5. Late completion (confirmed_dead=False) of an older detached iso1 NEVER taints or detaches the new iso2.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td)
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            real_w1_stop = None
            stop_entered = threading.Event()
            stop_release = threading.Event()
            try:
                r1 = ref.refine("迟到旧目录隔离首句", session_key="sess-r2-late")
                self.assertEqual(r1.used_fallback, "")
                w1 = ref._worker
                iso1 = ref._iso_root
                self.assertIsNotNone(w1)
                self.assertIsNotNone(iso1)
                assert w1 is not None and iso1 is not None
                sentinel1 = iso1 / _AGY_ISO_APP_DIR_NAME / "conversation_summaries.db"
                sentinel1.write_bytes(b"late-iso1-sentinel")
                real_w1_stop = w1.stop

                def _slow_stop_false(*, fast: bool = False) -> bool:
                    stop_entered.set()
                    stop_release.wait(timeout=5.0)
                    return False

                orig_wait = ref._wait_bg_stop_threads

                def _short_timeout_wait(*, timeout_sec: float = 2.0, iso_root: Path | None = None, join_all: bool = False) -> bool:
                    return orig_wait(timeout_sec=0.05, iso_root=iso_root, join_all=join_all)

                with patch.object(w1, "stop", side_effect=_slow_stop_false):
                    self.assertEqual(ref.evict_connections(), 1)
                    self.assertTrue(stop_entered.wait(timeout=5.0))
                    with patch.object(ref, "_wait_bg_stop_threads", side_effect=_short_timeout_wait):
                        r2 = ref.refine("超时切到新目录", session_key="sess-r2-late")
                self.assertEqual(r2.used_fallback, "")
                iso2 = ref._iso_root
                self.assertIsNotNone(iso2)
                assert iso2 is not None
                self.assertNotEqual(iso2, iso1)

                # Now release late iso1 stop thread (returning False) and wait until it finishes
                stop_release.set()
                dl_bg = time.monotonic() + 5.0
                while time.monotonic() < dl_bg:
                    with ref._state_lock:
                        if not ref._bg_stop_entries:
                            break
                    time.sleep(0.01)
                with ref._state_lock:
                    self.assertEqual(len(ref._bg_stop_entries), 0)
                    self.assertNotIn(iso1, ref._unconfirmed_dead_iso_roots)
                    self.assertEqual(len(ref._unconfirmed_dead_iso_roots), 0)
                # iso2 MUST still be owned and untouched by late iso1 failure!
                self.assertEqual(ref._iso_root, iso2)
                self.assertTrue(ref._wait_bg_stop_threads(timeout_sec=1.0, iso_root=iso2))
                self.assertTrue(sentinel1.is_file())
            finally:
                stop_release.set()
                if real_w1_stop is not None:
                    real_w1_stop(fast=True)
                ref.close()
            # close() cleanly destroys iso2 while detached iso1 stays untouched
            self.assertFalse(iso2.exists())
            self.assertTrue(iso1.is_dir())
            self.assertTrue(sentinel1.is_file())

    def test_r1_p1_1_dead_and_drifted_worker_never_sends_session_resume(self) -> None:
        """P1-1: Exited, clock-drifted, or mid-window-dead worker triggers cold rebuild with session/new and ZERO session/resume."""
        # 1. Idle worker exits naturally between Turn 1 and Turn 2
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td, scenario="exit_after_turn1")
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("自然退出首句", session_key="sess-nat-exit", fallback_context="full-ctx-token-A")
                self.assertEqual(r1.used_fallback, "")
                w1 = ref._worker
                self.assertIsNotNone(w1)
                assert w1 is not None
                w1.proc.wait(timeout=5.0)
                w1.t_out.join(timeout=5.0)

                r2 = ref.refine("自然退出次句", session_key="sess-nat-exit", fallback_context="full-ctx-token-A")
                self.assertEqual(r2.used_fallback, "")
                w2 = ref._worker
                self.assertIsNotNone(w2)
                assert w2 is not None
                self.assertNotEqual(w2.proc.pid, w1.proc.pid)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            self.assertEqual([e for e in rpcs if e["method"] == "session/resume"], [])
            new_calls = [e for e in rpcs if e["method"] == "session/new"]
            self.assertEqual(len(new_calls), 2)
            prompts_sent = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(prompts_sent), 2)
            self.assertIn("full-ctx-token-A", prompts_sent[1])

        # 2. Dual-clock sleep drift (>= 15s) between Turn 1 and Turn 2 rebuilds cold with ZERO session/resume
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            mono_now = [1000.0]
            wall_now = [1700000000.0]
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
                clock_fn=lambda: mono_now[0],
                wall_clock_fn=lambda: wall_now[0],
                idle_ttl_sec=3600.0,
            )
            try:
                r1 = ref.refine("时钟漂移首句", session_key="sess-drift", fallback_context="drift-ctx-B")
                self.assertEqual(r1.used_fallback, "")
                pid1 = ref._worker.proc.pid  # type: ignore[union-attr]

                # Simulate host sleep: wall clock jumps +45s while monotonic advances +1s
                mono_now[0] += 1.0
                wall_now[0] += 45.0
                r2 = ref.refine("时钟漂移次句", session_key="sess-drift", fallback_context="drift-ctx-B")
                self.assertEqual(r2.used_fallback, "")
                pid2 = ref._worker.proc.pid  # type: ignore[union-attr]
                self.assertNotEqual(pid2, pid1)
            finally:
                ref.close()

            rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
            self.assertEqual([e for e in rpcs if e["method"] == "session/resume"], [])
            prompts_sent = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(prompts_sent), 2)
            self.assertIn("drift-ctx-B", prompts_sent[1])

        # 3. Downstream microsecond race: worker dies AFTER _reap_unusable_worker_locked in refine()
        #    but BEFORE _run_acp_session() checks it -> spawns w2 ONCE, never sends session/resume, runs cold session/new.
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("竞态首句", session_key="sess-race-reap", fallback_context="race-ctx-C")
                self.assertEqual(r1.used_fallback, "")
                w1 = ref._worker
                self.assertIsNotNone(w1)
                assert w1 is not None
                orig_reap = ref._reap_unusable_worker_locked
                reap_calls = [0]

                def _kill_after_first_check(*, agy_bin: str, workdir: Path):
                    reap_calls[0] += 1
                    w = orig_reap(agy_bin=agy_bin, workdir=workdir)
                    if reap_calls[0] == 1 and w is w1:
                        # Worker dies right between refine()'s pre-check and _run_acp_session()
                        w1.stop(fast=True)
                    return w

                with patch.object(ref, "_reap_unusable_worker_locked", side_effect=_kill_after_first_check):
                    r2 = ref.refine("竞态次句", session_key="sess-race-reap", fallback_context="race-ctx-C")
                self.assertEqual(r2.used_fallback, "")
            finally:
                ref.close()

            events = _read_jsonl(log_file)
            spawns = [e for e in events if e.get("event") == "spawn"]
            rpcs = [e for e in events if e.get("event") == "rpc"]
            self.assertEqual(len(spawns), 2)
            self.assertEqual([e for e in rpcs if e["method"] == "session/resume"], [])
            prompts_sent = [e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"]
            self.assertEqual(len(prompts_sent), 2)
            self.assertIn("race-ctx-C", prompts_sent[1])

    def test_r1_p1_3_p1_4_session_close_protocol_tools_budget_and_latency(self) -> None:
        """P1-3 + P1-4 + R2 P2-1/P2-2: Strict session/close ACK (Mapping|None), tool/permission abort, shared budget cap, worker retirement & accurate latency_ms."""
        # 1. Valid session/close ACKs (sessionCapabilities.close = True with {} result, and JSON-RPC null result)
        #    trigger exactly one _hot_clean_session_files call targeting sid1 and keep worker healthy.
        for scen in ("close_cap_true", "session_close_result_null"):
            with self.subTest(valid_ack_scenario=scen), tempfile.TemporaryDirectory() as td:
                rt_dir, _, env = self._setup_fake_env(td, scenario=scen)
                env["AGY_TEST_WRITE_STORAGE"] = "1"
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", session_max_turns=1, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    r1 = ref.refine("合法关闭首句", session_key="sess-valid-ack")
                    self.assertEqual(r1.used_fallback, "")
                    sid1 = ref._threads[("sess-valid-ack", "agent")].conversation_id
                    iso_app = ref._get_iso_app_dir()
                    assert iso_app is not None
                    with patch(
                        "agent_voice_input.refiner_agy._hot_clean_session_files",
                        wraps=_hot_clean_session_files,
                    ) as hot_clean:
                        r2 = ref.refine("合法关闭次句", session_key="sess-valid-ack")
                    self.assertEqual(r2.used_fallback, "")
                    hot_clean.assert_called_once_with(iso_app, sid1)
                    self.assertIsNotNone(ref._worker)
                    self.assertFalse((iso_app / "brain" / sid1).exists())
                finally:
                    ref.close()

        # 2. Malformed session/close ACK (missing 'result' or non-Mapping/non-null primitive {"result": false})
        #    & tool_call / tool_call_update / session/request_permission MUST fail closed:
        #    explicitly verify hot_clean.assert_not_called() (not swallowed by outer except) AND retire worker.
        for scen in (
            "session_close_malformed_no_result",
            "session_close_result_false",
            "session_close_tool_call",
            "session_close_tool_call_update",
            "session_close_request_permission",
        ):
            with self.subTest(scenario=scen), tempfile.TemporaryDirectory() as td:
                rt_dir, _, env = self._setup_fake_env(td, scenario=scen)
                env["AGY_TEST_WRITE_STORAGE"] = "1"
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", session_max_turns=1, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    r1 = ref.refine("关闭校验首句", session_key="sess-close-guard")
                    self.assertEqual(r1.used_fallback, "")
                    sid1 = ref._threads[("sess-close-guard", "agent")].conversation_id
                    w1 = ref._worker
                    self.assertIsNotNone(w1)
                    assert w1 is not None

                    # Direct check: _close_session_on_worker returns (closed_ok=False, retire_worker=True)
                    closed_ok, retire_w = ref._close_session_on_worker(
                        w1, sid1, deadline=time.monotonic() + 2.0
                    )
                    self.assertFalse(closed_ok)
                    self.assertTrue(retire_w)

                    # End-to-end rotation retires worker and NEVER invokes _hot_clean_session_files
                    with patch(
                        "agent_voice_input.refiner_agy._hot_clean_session_files",
                        return_value=0,
                    ) as hot_clean:
                        r2 = ref.refine("关闭校验次句", session_key="sess-close-guard")
                    self.assertEqual(r2.used_fallback, "")
                    hot_clean.assert_not_called()
                    self.assertIsNone(ref._worker)
                finally:
                    ref.close()

        # 3. session_close_hang respects overall_deadline (NOT 2.5s!), retires hung worker, and settles latency_ms accurately
        with tempfile.TemporaryDirectory() as td:
            rt_dir, _, env = self._setup_fake_env(td, scenario="session_close_hang")
            env["AGY_TEST_WRITE_STORAGE"] = "1"
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", timeout_sec=5.0, session_max_turns=1, include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("挂起关闭首句", session_key="sess-close-hang")
                self.assertEqual(r1.used_fallback, "")
                self.assertIsNotNone(ref._worker)

                # Tighten turn budget to 0.8s so session/close is strictly capped well below 2.5s
                # while leaving ample headroom on busy CI runners for session/new + session/prompt.
                ref.cfg.refiner.timeout_sec = 0.8
                t0 = time.monotonic()
                r2 = ref.refine("挂起关闭次句", session_key="sess-close-hang")
                elapsed = time.monotonic() - t0
                self.assertEqual(r2.used_fallback, "")
                self.assertLess(elapsed, 2.0, f"session_close_hang exceeded bounded budget: {elapsed:.3f}s")
                self.assertGreaterEqual(r2.latency_ms, 300, f"latency_ms missed hot-cleanup wait: {r2.latency_ms}")
                self.assertIsNone(ref._worker, "timed-out session/close must retire uncertain worker")
            finally:
                ref.close()

        # 4. Multiple retired sessions share ONE single deadline; insufficient remaining budget skips without killing worker
        with tempfile.TemporaryDirectory() as td:
            rt_dir, log_file, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                r1 = ref.refine("共享预算首句", session_key="sess-shared-dl")
                self.assertEqual(r1.used_fallback, "")
                w = ref._worker
                self.assertIsNotNone(w)
                assert w is not None
                iso_app = ref._get_iso_app_dir()
                self.assertIsNotNone(iso_app)
                assert iso_app is not None
                for idx in range(4):
                    (iso_app / "brain" / f"old-batch-{idx}").mkdir(parents=True, exist_ok=True)
                    (iso_app / "brain" / f"old-batch-{idx}" / "note.txt").write_text("x", encoding="utf-8")

                # Drive _drain_retired_sessions_on_worker with a deterministic fake monotonic clock
                # (zero wall-clock sleep) so busy CI runners never race mid-RPC timeouts.
                fake_now = [1000.0]

                class _FakeTimeProxy:
                    def __getattr__(self, name: str) -> Any:
                        if name == "monotonic":
                            return lambda: fake_now[0]
                        return getattr(time, name)

                fake_time = _FakeTimeProxy()
                orig_close = ref._close_session_on_worker

                def _stepped_close(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
                    res = orig_close(*args, **kwargs)
                    fake_now[0] += 0.22
                    return res

                with (
                    patch("agent_voice_input.refiner_agy.time", fake_time),
                    patch("agent_voice_input._os_compat.time", fake_time),
                    patch.object(ref, "_close_session_on_worker", side_effect=_stepped_close),
                ):
                    # Low remaining budget (< _AGY_HOT_CLEANUP_MIN_BUDGET_SEC): skips immediately, 0 RPCs, worker kept
                    ref._queue_retired_sid("old-skip-1")
                    self.assertTrue(
                        ref._drain_retired_sessions_on_worker(
                            w, deadline=fake_now[0] + (_AGY_HOT_CLEANUP_MIN_BUDGET_SEC * 0.5)
                        )
                    )
                    self.assertTrue(w.is_alive())
                    rpcs_before = [
                        e for e in _read_jsonl(log_file) if e.get("event") == "rpc" and e["method"] == "session/close"
                    ]
                    self.assertEqual(len(rpcs_before), 0)

                    # Queue 4 sessions advancing 0.22s per session/close under a 0.55s shared budget
                    # -> executes exactly 2 (remaining 0.11s < 0.15s min budget), stops cleanly before 3rd & keeps worker.
                    for idx in range(4):
                        ref._queue_retired_sid(f"old-batch-{idx}")
                    ok_batch = ref._drain_retired_sessions_on_worker(w, deadline=fake_now[0] + 0.55)

                self.assertTrue(ok_batch)
                self.assertTrue(w.is_alive())
                rpcs_after = [
                    e for e in _read_jsonl(log_file) if e.get("event") == "rpc" and e["method"] == "session/close"
                ]
                self.assertEqual(
                    [e.get("params", {}).get("sessionId") for e in rpcs_after],
                    ["old-batch-0", "old-batch-1"],
                )
                self.assertFalse((iso_app / "brain" / "old-batch-0").exists())
                self.assertFalse((iso_app / "brain" / "old-batch-1").exists())
                self.assertTrue((iso_app / "brain" / "old-batch-2").is_dir())
                self.assertTrue((iso_app / "brain" / "old-batch-3").is_dir())
            finally:
                ref.close()

    def test_r1_p2_1_p2_3_p2_4_sid_strict_hot_clean_errors_and_doctor_hints(self) -> None:
        """P2-1 raw SID rejection, P2-3 hot-clean OSError accounting & summary log, P2-4 doctor/setup hints."""
        # P2-1: Raw sessionId with trailing newline or spaces is rejected without silent .strip() caching
        for scen in ("invalid_sid_newline", "invalid_sid_spaces"):
            with self.subTest(scenario=scen), tempfile.TemporaryDirectory() as td:
                rt_dir, _, env = self._setup_fake_env(td, scenario=scen)
                ref = AgyRefiner(
                    Config(refiner=RefinerConfig(provider="agy", max_retries=0, include_git_status=False)),
                    env=env,
                    runtime_dir=rt_dir,
                )
                try:
                    res = ref.refine("非法会话号测试", session_key="sess-bad-sid")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertIn("invalid sessionId", res.warning)
                    self.assertEqual(ref._threads[("sess-bad-sid", "agent")].conversation_id, "")
                finally:
                    ref.close()

        # P2-3: _hot_clean_session_files distinguishes FileNotFoundError (0) vs PermissionError (>0) on lstat,
        #       and cold cleanup / close emits one redacted summary INFO log when > 0.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing_app = root / "missing_app"
            self.assertEqual(_hot_clean_session_files(missing_app, "valid-sid-1"), 0)
            with patch("agent_voice_input.refiner_agy.os.lstat", side_effect=PermissionError("lstat denied")):
                self.assertEqual(_hot_clean_session_files(root, "valid-sid-1"), 1)

            rt_dir, _, env = self._setup_fake_env(td)
            ref = AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy", include_git_status=False)),
                env=env,
                runtime_dir=rt_dir,
            )
            try:
                ref._hot_clean_skipped_errors = 3
                with self.assertLogs("agent_voice_input.refiner_agy", level="INFO") as cm_sum:
                    ref._cold_clean_after_worker_stop()
                self.assertIn("agy hot cleanup deferred 3 file error(s) prior to cold cleanup", "\n".join(cm_sum.output))
                self.assertEqual(ref._hot_clean_skipped_errors, 0)
            finally:
                ref.close()

        # P2-4: Static doctor hints agy >= 1.6.7 & doctor --ping (zero subprocesses); ping fix hints & init template aligned
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_agy = _make_fake_agy(root / "bin")
            env = {"HOME": str(root), "PATH": str(root / "bin"), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(root / "rt")}
            cfg = Config(refiner=RefinerConfig(provider="agy"))
            buf = io.StringIO()
            with (
                patch.object(sys, "stdout", buf),
                patch.object(cli_doctor, "_doctor_check_platform", lambda _st: None),
                patch.object(cli_doctor, "_doctor_check_daemon_and_session", lambda _st: None),
                patch("subprocess.Popen", side_effect=AssertionError("static doctor must not spawn subprocess")),
                patch("subprocess.run", side_effect=AssertionError("static doctor must not spawn subprocess")),
            ):
                cli_doctor._cmd_doctor(cfg, env, as_json=False, ping=False, remote_ping=False)
            out = buf.getvalue()
            self.assertIn("agy >= 1.6.7", out)
            self.assertIn("doctor --ping", out)
            self.assertIn("isolation flag compatibility", out)
            self.assertIn(str(fake_agy), out)

            hint_up = cli_doctor._ping_failure_fix_hint(
                "FAIL (12ms: agy CLI version is too old; upgrade to agy >= 1.6.7)",
                provider="agy",
                env=env,
                cfg=cfg,
            )
            self.assertIsNotNone(hint_up)
            assert hint_up is not None
            self.assertIn("agy >= 1.6.7", hint_up)

            hint_auth = cli_doctor._ping_failure_fix_hint(
                "FAIL (12ms: agy authentication required (code=-32000; run 'agy login'))",
                provider="agy",
                env=env,
                cfg=cfg,
            )
            self.assertIsNotNone(hint_auth)
            assert hint_auth is not None
            self.assertIn("agy login", hint_auth)

            init_toml = cli_setup._render_init_config_toml(refiner_provider="agy")
            self.assertIn("agy >= 1.6.7", init_toml)
            self.assertIn("doctor --ping", init_toml)


if __name__ == "__main__":
    unittest.main()
