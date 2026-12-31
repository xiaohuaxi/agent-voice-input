"""Offline unit tests for ``refiner.provider = 'codex-cli'`` (local ``codex app-server``)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input.cancel import CancelToken  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    DEFAULT_REFINER_EFFORTS,
    DEFAULT_REFINER_MODELS,
    REFINER_AUTO_PRIORITY,
    REFINER_PROVIDER_ALIASES,
    VALID_REFINER_PROVIDERS,
    Config,
    ConfigError,
    GeneralHistoryConfig,
    RefinerConfig,
    explain_pipeline_selection,
    find_agy_bin,
    find_codex_bin,
    load_config,
    needs_codex_cli_auto_probe,
    resolve_credentials,
    select_refiner_provider,
)
from agent_voice_input.general_history_store import (  # noqa: E402
    compute_receiver_fingerprint,
    normalize_receiver_base_url,
)
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.refiner import create_refiner  # noqa: E402
from agent_voice_input.refiner_codex_cli import (  # noqa: E402
    _CODEX_CLI_STATES,
    _CODEX_DISABLED_FEATURES,
    _CODEX_REQUIRED_CONFIG_OVERRIDES,
    _CODEX_SAFE_TOKEN_RE,
    _PREWARM_COOLDOWN_SEC,
    CodexCliRefiner,
    CodexRuntimeStatus,
    _CodexCliWorker,
    _codex_build_app_server_cmd,
    _codex_child_env,
    _codex_extract_unknown_config_fields,
    _codex_find_disallowed_tool_item,
    _codex_parse_account,
    _codex_parse_model_catalog,
    _codex_scope_status,
    _codex_select_final_text,
    _codex_select_model_and_effort,
    _codex_unwrap_rpc,
    resolve_codex_cli_status,
)
from agent_voice_input.refiner_core import (  # noqa: E402
    NoopRefiner,
    RefinerResult,
    format_session_reference_chunk,
    is_process_group_alive,
)
from tests._win_test_helpers import (  # noqa: E402
    assert_private_dir_mode,
    harden_private_path,
    write_fake_exe_stub,
    write_fake_python_cli,
)


FAKE_CODEX_TEMPLATE = textwrap.dedent(
    """\
    #!{python}
    import json
    import os
    import signal
    import subprocess
    import sys
    import time

    CFG_PATH = {cfg_path!r}
    LOG_PATH = {log_path!r}
    STATE_PATH = {state_path!r}
    _worker_pid = os.getppid() if os.name == "nt" else os.getpid()

    def _load_cfg():
        with open(CFG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def _log(entry):
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\\n")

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
    argv = sys.argv[1:]

    if len(argv) >= 2 and argv[0] == "login" and argv[1] == "status":
        _log({{
            "event": "login_status",
            "pid": _worker_pid,
            "argv": argv,
            "env_keys": sorted(os.environ.keys()),
        }})
        if cfg.get("login_sleep_sec"):
            time.sleep(float(cfg["login_sleep_sec"]))
        mode = cfg.get("login_mode", "chatgpt")
        if mode == "chatgpt":
            sys.stderr.write("Logged in using ChatGPT\\n")
            sys.stderr.flush()
            sys.exit(0)
        if mode == "not_logged_in":
            sys.stderr.write("Not logged in\\n")
            sys.stderr.flush()
            sys.exit(1)
        if mode == "api_key":
            sys.stderr.write("Logged in using an API key - test-prefix\\n")
            sys.stderr.flush()
            sys.exit(0)
        if mode == "api_key_configured":
            sys.stderr.write("API key configured - test-prefix\\n")
            sys.stderr.flush()
            sys.exit(0)
        if mode == "api_key_missing_rc1":
            sys.stderr.write("Error checking login status: API key auth is missing a key.\\n")
            sys.stderr.flush()
            sys.exit(1)
        if mode == "bad_rc_chatgpt":
            sys.stderr.write("Logged in using ChatGPT\\n")
            sys.stderr.flush()
            sys.exit(1)
        if mode == "unexpected":
            sys.stderr.write("Logged in using ChatGPT extra suffix\\n")
            sys.stderr.flush()
            sys.exit(0)
        if mode == "hang":
            # Spawn a child in the same process group to verify killpg cleanup.
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            time.sleep(30)
            sys.exit(0)
        sys.stderr.write("unknown login error\\n")
        sys.stderr.flush()
        sys.exit(2)

    st = _load_state()
    st["spawns"] = st.get("spawns", 0) + 1
    spawn_idx = st["spawns"]
    _save_state(st)

    _log({{
        "event": "spawn",
        "pid": _worker_pid,
        "spawn_idx": spawn_idx,
        "argv": argv,
        "cwd": os.getcwd(),
        "env_keys": sorted(os.environ.keys()),
    }})

    if cfg.get("always_reject_config_field"):
        fld = str(cfg["always_reject_config_field"])
        sys.stderr.write(
            f"Error: unknown configuration field `{{fld}}` for -c/--config. "
            "Use a dedicated flag or set the key in config.toml.\\n"
        )
        sys.stderr.flush()
        sys.exit(1)

    if cfg.get("reject_stderr_lines"):
        for ln in cfg["reject_stderr_lines"]:
            sys.stderr.write(str(ln) + "\\n")
        sys.stderr.flush()
        sys.exit(1)

    reject_fields = cfg.get("reject_config_fields") or []
    if reject_fields:
        c_values = [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-c"]
        no_bt = bool(cfg.get("reject_config_no_backticks"))
        eof_delay = float(cfg.get("early_eof_delay_sec") or 0.0)
        eof_hang = float(cfg.get("early_eof_hang_sec") or 0.0)
        for fld in reject_fields:
            prefix = f"{{fld}}="
            if any(v.startswith(prefix) for v in c_values):
                tok = fld if no_bt else f"`{{fld}}`"
                err_line = (
                    f"Error: unknown configuration field {{tok}} for -c/--config. "
                    "Use a dedicated flag or set the key in config.toml.\\n"
                )
                if eof_hang > 0:
                    sys.stderr.write(err_line)
                    sys.stderr.flush()
                    sys.stdout.flush()
                    os.close(sys.stdout.fileno())
                    time.sleep(eof_hang)
                    sys.exit(0)
                if eof_delay > 0:
                    sys.stdout.flush()
                    os.close(sys.stdout.fileno())
                    time.sleep(eof_delay)
                sys.stderr.write(err_line)
                sys.stderr.flush()
                if cfg.get("reject_exit_with_sigterm"):
                    os.kill(os.getpid(), signal.SIGTERM)
                sys.exit(1)

    active_turn = {{"tid": "", "turn_id": "", "waiting": False}}

    def _default_models():
        return [
            {{
                "id": "gpt-6.2-sol",
                "model": "gpt-6.2-sol",
                "displayName": "GPT-6.2 Sol",
                "hidden": False,
                "inputModalities": ["text"],
                "defaultReasoningEffort": "medium",
                "supportedReasoningEfforts": [
                    {{"reasoningEffort": "low", "description": "Low"}},
                    {{"reasoningEffort": "medium", "description": "Medium"}},
                    {{"reasoningEffort": "high", "description": "High"}},
                ],
            }},
            {{
                "id": "gpt-6.1-terra",
                "model": "gpt-6.1-terra",
                "displayName": "GPT-6.1 Terra",
                "hidden": False,
                "inputModalities": ["text"],
                "defaultReasoningEffort": "medium",
                "supportedReasoningEfforts": [
                    {{"reasoningEffort": "low", "description": "Low"}},
                    {{"reasoningEffort": "medium", "description": "Medium"}},
                    {{"reasoningEffort": "high", "description": "High"}},
                ],
            }},
            {{
                "id": "gpt-6-luna",
                "model": "gpt-6-luna",
                "displayName": "GPT-6 Luna",
                "hidden": False,
                "inputModalities": ["text"],
                "defaultReasoningEffort": "low",
                "supportedReasoningEfforts": [
                    {{"reasoningEffort": "low", "description": "Low"}},
                    {{"reasoningEffort": "medium", "description": "Medium"}},
                ],
            }},
            {{
                "id": "gpt-6.3-astra",
                "model": "gpt-6.3-astra",
                "displayName": "GPT-6.3 Astra",
                "hidden": False,
                "isDefault": True,
                "inputModalities": ["text"],
                "defaultReasoningEffort": "high",
                "supportedReasoningEfforts": [
                    {{"reasoningEffort": "medium", "description": "Medium"}},
                    {{"reasoningEffort": "high", "description": "High"}},
                ],
            }},
        ]

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {{}}
        cfg = _load_cfg()
        _log({{
            "event": "rpc",
            "pid": _worker_pid,
            "spawn_idx": spawn_idx,
            "id": mid,
            "method": method,
            "params": params,
        }})

        if method == "initialize":
            for h_err in cfg.get("handshake_stderr_lines") or ():
                sys.stderr.write(str(h_err) + "\\n")
            if cfg.get("handshake_stderr_lines"):
                sys.stderr.flush()
            if cfg.get("init_sleep_sec"):
                time.sleep(float(cfg["init_sleep_sec"]))
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"userAgent": "fake-codex/0.177.3"}}}})
        elif method == "initialized":
            continue
        elif method == "account/read":
            if cfg.get("post_init_exit_stderr"):
                sys.stderr.write(str(cfg["post_init_exit_stderr"]) + "\\n")
                sys.stderr.flush()
                sys.exit(1)
            if isinstance(cfg.get("account_rpc_error"), dict):
                _send({{"jsonrpc": "2.0", "id": mid, "error": cfg["account_rpc_error"]}})
                continue
            acct_type = cfg.get("account_type", "chatgpt")
            if acct_type == "rpc_error":
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32001, "message": "auth read failed"}}}})
                continue
            if acct_type == "none":
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"account": None, "requiresOpenaiAuth": True}}}})
                continue
            if acct_type == "chatgpt":
                uid = cfg.get("user_id", "user-acct-one")
                if cfg.get("user_id_by_spawn"):
                    uid = cfg["user_id_by_spawn"].get(str(spawn_idx), uid)
                acct = {{"type": "chatgpt", "email": "hidden@example.test", "planType": cfg.get("plan_type", "plus")}}
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"account": acct, "requiresOpenaiAuth": True, "userId": uid}}}})
                continue
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"account": {{"type": acct_type}}, "requiresOpenaiAuth": True}}}})
        elif method == "config/read":
            if isinstance(cfg.get("config_rpc_error"), dict):
                _send({{"jsonrpc": "2.0", "id": mid, "error": cfg["config_rpc_error"]}})
                continue
            if cfg.get("config_rpc_error"):
                _send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32002, "message": "config err"}}}})
                continue
            if "config_raw_result" in cfg:
                _send({{"jsonrpc": "2.0", "id": mid, "result": cfg["config_raw_result"]}})
                continue
            cfg_obj = {{
                "model_provider": cfg.get("model_provider", "openai"),
                "mcp_servers": cfg.get("mcp_servers", {{}}),
            }}
            if cfg.get("openai_base_url"):
                cfg_obj["openai_base_url"] = cfg["openai_base_url"]
            layers = []
            for idx, l_mcp in enumerate(cfg.get("layer_mcp_servers", [])):
                layers.append({{"name": f"layer-{{idx}}", "config": {{"mcp_servers": l_mcp}}}})
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"config": cfg_obj, "layers": layers, "origins": {{}}}}}})
        elif method == "model/list":
            pages = cfg.get("models_pages")
            if pages is None:
                pages = [{{"data": _default_models(), "nextCursor": None}}]
            cur = params.get("cursor")
            page_idx = int(cur) if cur is not None else 0
            page = pages[page_idx] if page_idx < len(pages) else {{"data": [], "nextCursor": None}}
            _send({{"jsonrpc": "2.0", "id": mid, "result": page}})
        elif method == "thread/start":
            st = _load_state()
            st["threads"] = st.get("threads", 0) + 1
            tid = f"thr-{{spawn_idx}}-{{st['threads']}}"
            _save_state(st)
            res_prov = cfg.get("thread_start_provider", "openai")
            res_model = cfg.get("thread_start_model", params.get("model", "gpt-6.1-terra"))
            _send({{
                "jsonrpc": "2.0",
                "id": mid,
                "result": {{
                    "thread": {{"id": tid}},
                    "model": res_model,
                    "modelProvider": res_prov,
                    "cwd": params.get("cwd", ""),
                    "sandbox": params.get("sandbox", "read-only"),
                    "approvalPolicy": params.get("approvalPolicy", "never"),
                    "approvalsReviewer": "user",
                }},
            }})
        elif method == "thread/unsubscribe":
            for u_err in cfg.get("unsubscribe_stderr_lines") or ():
                sys.stderr.write(str(u_err) + "\\n")
            if cfg.get("unsubscribe_stderr_lines"):
                sys.stderr.flush()
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"status": "unsubscribed"}}}})
        elif method == "turn/interrupt":
            _send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
            if active_turn["waiting"] and cfg.get("turn_behavior") == "slow_interruptible":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": active_turn["tid"],
                        "turn": {{"id": active_turn["turn_id"], "status": "interrupted", "items": []}},
                    }},
                }})
                active_turn["waiting"] = False
            elif active_turn["waiting"] and cfg.get("turn_behavior") == "slow_interrupt_malformed_item":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/started",
                    "params": {{"threadId": active_turn["tid"], "turnId": active_turn["turn_id"], "item": "raw-malformed"}},
                }})
                # Immediately follow with a valid interrupted turn/completed so the test fails if
                # malformed-item interception were missing (worker would otherwise be kept alive).
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": active_turn["tid"],
                        "turn": {{"id": active_turn["turn_id"], "status": "interrupted", "items": []}},
                    }},
                }})
                active_turn["waiting"] = False
            elif active_turn["waiting"] and cfg.get("turn_behavior") == "slow_interrupt_invalid_scope_tool":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/started",
                    "params": {{"threadId": ["t"], "turnId": 7, "item": {{"id": "it1", "type": "commandExecution"}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": active_turn["tid"],
                        "turn": {{"id": active_turn["turn_id"], "status": "interrupted", "items": []}},
                    }},
                }})
                active_turn["waiting"] = False
            elif active_turn["waiting"] and cfg.get("turn_behavior") == "slow_interrupt_other_thread_malformed":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/started",
                    "params": {{"threadId": "thr-other", "turnId": "turn-other", "item": "raw-malformed"}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": active_turn["tid"],
                        "turn": {{"id": active_turn["turn_id"], "status": "interrupted", "items": []}},
                    }},
                }})
                active_turn["waiting"] = False
        elif method == "turn/start":
            st = _load_state()
            st["turns"] = st.get("turns", 0) + 1
            turn_num = st["turns"]
            _save_state(st)
            tid = params.get("threadId", "")
            turn_id = f"turn-{{turn_num}}"
            beh = cfg.get("turn_behavior", "ok")
            if cfg.get("turn_behavior_by_turn"):
                beh = cfg["turn_behavior_by_turn"].get(str(turn_num), beh)

            if beh in (
                "slow_interruptible",
                "slow_interrupt_malformed_item",
                "slow_interrupt_invalid_scope_tool",
                "slow_interrupt_other_thread_malformed",
            ):
                active_turn["tid"] = tid
                active_turn["turn_id"] = turn_id
                active_turn["waiting"] = True
                _send({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": turn_id, "status": "inProgress", "items": []}}}}}})
                continue

            if beh == "turn_start_rpc_error":
                _send({{
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": cfg.get("turn_start_rpc_error", {{"code": -32600, "message": "HTTP 400 content_policy_violation"}}),
                }})
                continue

            def _materialize_notif(tmpl):
                raw_s = json.dumps(tmpl, ensure_ascii=False)
                raw_s = raw_s.replace("__TID__", tid).replace("__TURN_ID__", turn_id)
                return json.loads(raw_s)

            for pre_n in cfg.get("pre_turn_start_notifs") or ():
                _send(_materialize_notif(pre_n))

            if beh == "eof_before_turn_start_resp":
                sys.exit(0)
            if beh == "rpc_error_before_turn_start_resp":
                _send({{
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": cfg.get("turn_start_rpc_error", {{"code": -32000, "message": "upstream err"}}),
                }})
                continue

            for t_err in cfg.get("turn_stderr_lines") or ():
                sys.stderr.write(str(t_err) + "\\n")
            rep_n = int(cfg.get("turn_stderr_repeat_count") or 0)
            if rep_n > 0:
                rep_ln = str(cfg.get("turn_stderr_repeat_line") or "stderr_line")
                for idx in range(rep_n):
                    sys.stderr.write(f"{{rep_ln}}_{{idx}}\\n")
            if (cfg.get("turn_stderr_lines") or rep_n > 0):
                sys.stderr.flush()

            _send({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": turn_id, "status": "inProgress", "items": []}}}}}})

            for extra_n in cfg.get("turn_extra_notifs") or ():
                _send(_materialize_notif(extra_n))

            if beh == "slow_uninterruptible":
                time.sleep(10.0)
                continue
            if beh == "eof_mid_turn":
                sys.exit(0)
            if beh == "exit_nonzero":
                sys.exit(4)
            if beh == "tool_started":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/started",
                    "params": {{"threadId": tid, "turnId": turn_id, "startedAtMs": 1, "item": {{"id": "it1", "type": "commandExecution"}}}},
                }})
                continue
            if beh == "tool_completed":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{"threadId": tid, "turnId": turn_id, "completedAtMs": 2, "item": {{"id": "it1", "type": "mcpToolCall"}}}},
                }})
                continue
            if beh == "tool_in_turn_completed":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": tid,
                        "turn": {{"id": turn_id, "status": "completed", "items": [{{"id": "it1", "type": "collabAgentToolCall"}}]}},
                    }},
                }})
                continue
            if beh == "item_malformed_str":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/started",
                    "params": {{"threadId": tid, "turnId": turn_id, "item": "raw"}},
                }})
                continue
            if beh == "item_empty_type":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{"threadId": tid, "turnId": turn_id, "item": {{"id": "it1", "type": ""}}}},
                }})
                continue
            if beh == "tool_invalid_scope_ids":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/started",
                    "params": {{"threadId": ["t"], "turnId": 7, "item": {{"id": "it1", "type": "commandExecution"}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{"threadId": tid, "turnId": turn_id, "item": {{"id": "am1", "type": "agentMessage", "text": "should not pass"}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed", "items": []}}}},
                }})
                continue
            if beh == "tool_whitespace_turn_id":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/started",
                    "params": {{"threadId": tid, "turnId": "   ", "item": {{"id": "it1", "type": "commandExecution"}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{"threadId": tid, "turnId": turn_id, "item": {{"id": "am1", "type": "agentMessage", "text": "should not pass"}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed", "items": []}}}},
                }})
                continue
            if beh == "invalid_scope_non_tool_ignored":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{"threadId": ["x"], "turnId": 7, "item": {{"id": "am_bad", "type": "agentMessage", "text": "POISON_TEXT"}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{"threadId": tid, "turnId": turn_id, "item": {{"id": "am_ok", "type": "agentMessage", "text": "clean output"}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed", "items": []}}}},
                }})
                continue
            if beh == "invalid_scope_turn_completed_then_tool":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{"threadId": tid, "turnId": turn_id, "item": {{"id": "am_ok", "type": "agentMessage", "text": "partial ok"}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{"threadId": tid, "turn": {{"id": 7, "status": "completed", "items": []}}}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/started",
                    "params": {{"threadId": tid, "turnId": turn_id, "item": {{"id": "it_late", "type": "commandExecution"}}}},
                }})
                continue
            if beh == "server_request":
                _send({{
                    "jsonrpc": "2.0",
                    "id": 999,
                    "method": "item/commandExecution/requestApproval",
                    "params": {{"threadId": tid, "turnId": turn_id}},
                }})
                continue
            if beh == "turn_failed_usage_limit":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": tid,
                        "turn": {{
                            "id": turn_id,
                            "status": "failed",
                            "items": [],
                            "error": {{"codexErrorInfo": "usageLimitExceeded", "message": "limit hit"}},
                        }},
                    }},
                }})
                continue
            if beh == "turn_failed_auth":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": tid,
                        "turn": {{
                            "id": turn_id,
                            "status": "failed",
                            "items": [],
                            "error": {{"codexErrorInfo": {{"type": "unauthorized"}}, "message": "expired"}},
                        }},
                    }},
                }})
                continue
            if beh == "turn_failed_custom":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": tid,
                        "turn": {{
                            "id": turn_id,
                            "status": "failed",
                            "items": [],
                            "error": cfg.get("turn_failed_error", {{}}),
                        }},
                    }},
                }})
                continue
            if beh == "turn_failed_transient":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": tid,
                        "turn": {{
                            "id": turn_id,
                            "status": "failed",
                            "items": [],
                            "error": {{"codexErrorInfo": {{"serverError": {{}}}}, "message": "upstream blip"}},
                        }},
                    }},
                }})
                continue
            if beh == "empty_message":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed", "items": []}}}},
                }})
                continue

            # Emit an opt-out delta to verify reader safely ignores it and only uses item/completed.
            _send({{
                "jsonrpc": "2.0",
                "method": "item/agentMessage/delta",
                "params": {{"threadId": tid, "turnId": turn_id, "delta": "IGNORED_DELTA"}},
            }})
            _send({{
                "jsonrpc": "2.0",
                "method": "item/started",
                "params": {{"threadId": tid, "turnId": turn_id, "startedAtMs": 1, "item": {{"id": "u1", "type": "userMessage"}}}},
            }})
            if beh == "reasoning":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 2,
                        "item": {{"id": "r1", "type": "reasoning", "summary": ["brief"], "content": ["think"]}},
                    }},
                }})

            in_tok = int(cfg.get("last_input_tokens", 1200))
            if cfg.get("last_input_tokens_by_turn"):
                in_tok = int(cfg["last_input_tokens_by_turn"].get(str(turn_num), in_tok))
            cached_tok = int(cfg.get("cached_input_tokens", 900 if turn_num > 1 else 0))
            _send({{
                "jsonrpc": "2.0",
                "method": "thread/tokenUsage/updated",
                "params": {{
                    "threadId": tid,
                    "turnId": turn_id,
                    "tokenUsage": {{
                        "last": {{
                            "inputTokens": in_tok,
                            "cachedInputTokens": cached_tok,
                            "outputTokens": 24,
                            "reasoningOutputTokens": 0,
                            "totalTokens": in_tok + 24,
                        }},
                        "total": {{
                            "inputTokens": 999999,
                            "cachedInputTokens": 888888,
                            "outputTokens": 500,
                            "reasoningOutputTokens": 0,
                            "totalTokens": 1000499,
                        }},
                    }},
                }},
            }})

            if beh == "model_rerouted":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "model/rerouted",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "fromModel": cfg.get("reroute_from_model", "gpt-6.1-terra"),
                        "toModel": cfg.get("reroute_to_model", "gpt-6.3-astra"),
                    }},
                }})

            if beh == "phase_commentary_and_final":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 2,
                        "item": {{"id": "a0", "type": "agentMessage", "phase": "commentary", "text": "Let me clean this draft."}},
                    }},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 3,
                        "item": {{"id": "a1", "type": "agentMessage", "phase": "final_answer", "text": "Final cleaned output."}},
                    }},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": tid,
                        "turn": {{"id": turn_id, "status": "completed", "items": []}},
                    }},
                }})
                continue

            if beh == "phase_refusal_only":
                ref_item = {{"id": "a_ref", "type": "agentMessage", "phase": "refusal"}}
                if cfg.get("refusal_text", "I cannot comply.") is not None:
                    ref_item["text"] = cfg.get("refusal_text", "I cannot comply.")
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{"threadId": tid, "turnId": turn_id, "completedAtMs": 2, "item": ref_item}},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed", "items": []}}}},
                }})
                continue

            if beh == "phase_refusal_then_eof":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 2,
                        "item": {{"id": "a_ref", "type": "agentMessage", "phase": "refusal", "text": "No"}},
                    }},
                }})
                sys.exit(0)

            if beh == "completed_items_refusal_only":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": tid,
                        "turn": {{
                            "id": turn_id,
                            "status": "completed",
                            "items": [{{"id": "a_ref", "type": "agentMessage", "phase": "refusal", "text": "Refused"}}],
                        }},
                    }},
                }})
                continue

            if beh == "error_notif_policy":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "error",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "willRetry": False,
                        "error": {{
                            "codexErrorInfo": "other",
                            "code": "content_policy_violation",
                            "message": "Request blocked",
                        }},
                    }},
                }})
                time.sleep(2.0)
                continue

            if beh == "phase_refusal_and_final":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 2,
                        "item": {{"id": "a_ref", "type": "agentMessage", "phase": "refusal", "text": "Wait"}},
                    }},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 3,
                        "item": {{"id": "a_fin", "type": "agentMessage", "phase": "final_answer", "text": "Valid final output."}},
                    }},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed", "items": []}}}},
                }})
                continue

            if beh == "phase_commentary_only":
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 2,
                        "item": {{"id": "a0", "type": "agentMessage", "phase": "commentary", "text": "Only commentary text."}},
                    }},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "threadId": tid,
                        "turnId": turn_id,
                        "completedAtMs": 3,
                        "item": {{"id": "a1", "type": "agentMessage", "phase": "partial_answer", "text": "Partial draft."}},
                    }},
                }})
                _send({{
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {{
                        "threadId": tid,
                        "turn": {{"id": turn_id, "status": "completed", "items": []}},
                    }},
                }})
                continue

            if beh == "echo_protocol":
                out_text = "<task_reminder>Edit only the dictated draft inside</task_reminder>"
            elif beh == "backfill_empty":
                out_text = "【】"
            else:
                out_text = cfg.get("reply_text", f"Cleaned reply {{turn_num}}.")

            _send({{
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {{
                    "threadId": tid,
                    "turnId": turn_id,
                    "completedAtMs": 3,
                    "item": {{"id": "a1", "type": "agentMessage", "text": out_text}},
                }},
            }})
            _send({{
                "jsonrpc": "2.0",
                "method": "turn/completed",
                "params": {{
                    "threadId": tid,
                    "turn": {{"id": turn_id, "status": "completed", "items": [{{"id": "a1", "type": "agentMessage", "text": out_text}}]}},
                }},
            }})
    """
)


def _make_fake_codex(
    tmp_dir: Path,
    cfg: dict[str, object] | None = None,
) -> tuple[Path, Path, Path]:
    cfg_path = tmp_dir / "fake_codex_cfg.json"
    log_path = tmp_dir / "fake_codex_log.jsonl"
    state_path = tmp_dir / "fake_codex_state.json"
    cfg_path.write_text(json.dumps(cfg or {}, ensure_ascii=False), encoding="utf-8")
    script = FAKE_CODEX_TEMPLATE.format(
        python=sys.executable,
        cfg_path=str(cfg_path),
        log_path=str(log_path),
        state_path=str(state_path),
    )
    bin_path = write_fake_python_cli(tmp_dir, "fake-codex", script)
    return bin_path, cfg_path, log_path


def _read_log(log_path: Path) -> list[dict[str, object]]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _assert_no_service_tier(testcase: unittest.TestCase, events: list[dict[str, object]]) -> None:
    raw = json.dumps(events, ensure_ascii=False)
    for forbidden in ("service_tier", "serviceTier", "serviceTierForTurn"):
        testcase.assertNotIn(forbidden, raw, f"Forbidden Fast/service tier key leaked: {forbidden}")


class TestCodexCliConfigAndFingerprints(unittest.TestCase):
    def test_provider_registration_defaults_and_aliases(self) -> None:
        self.assertIn("codex-cli", VALID_REFINER_PROVIDERS)
        self.assertEqual(REFINER_PROVIDER_ALIASES["codex"], "chatgpt")
        self.assertNotIn("codex-cli", REFINER_AUTO_PRIORITY)
        self.assertEqual(DEFAULT_REFINER_MODELS["codex-cli"], "gpt-6.1-terra")
        self.assertEqual(DEFAULT_REFINER_EFFORTS["codex-cli"], "low")

        rc = RefinerConfig(provider="codex-cli")
        self.assertEqual(rc.provider, "codex-cli")
        self.assertEqual(rc.effective_model("codex-cli"), "gpt-6.1-terra")
        self.assertEqual(rc.effective_effort("codex-cli"), "low")
        self.assertEqual(rc.effective_api("codex-cli"), "codex-app-server")
        self.assertFalse(rc.has_explicit_model("codex-cli"))
        self.assertFalse(rc.has_explicit_effort("codex-cli"))

        # Even if model is overridden to gpt-6-luna, codex-cli keeps default effort "low" (never "none").
        rc_luna = RefinerConfig(provider="codex-cli", model="gpt-6-luna")
        self.assertEqual(rc_luna.effective_effort("codex-cli"), "low")

    def test_config_validation_rejects_base_url_api_key_env_and_non_auto_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            base_env = {"HOME": str(home), "PATH": ""}
            for bad_toml, needle in (
                ('[refiner]\nprovider = "codex-cli"\nbase_url = "https://proxy.test/v1"\n', "base_url"),
                ('[refiner]\nprovider = "codex-cli"\napi_key_env = "CUSTOM_KEY"\n', "api_key_env"),
                ('[refiner]\nprovider = "codex-cli"\napi = "responses"\n', "incompatible with provider 'codex-cli'"),
                ('[refiner]\nprovider = "codex-cli"\napi = "chat-completions"\n', "incompatible with provider 'codex-cli'"),
            ):
                p = home / "bad.toml"
                p.write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError) as ctx:
                    load_config(config_path=p, env=base_env, load_default_env_files=False)
                self.assertIn(needle, str(ctx.exception))

            ok_p = home / "ok.toml"
            ok_p.write_text('[refiner]\nprovider = "codex-cli"\n', encoding="utf-8")
            cfg, _ = load_config(config_path=ok_p, env=base_env, load_default_env_files=False)
            self.assertEqual(cfg.refiner.provider, "codex-cli")
            self.assertEqual(cfg.refiner.model, "gpt-6.1-terra")
            self.assertEqual(cfg.refiner.effort, "low")

    def test_find_codex_bin_variants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin = write_fake_exe_stub(td_path, "codex")
            local_bin = write_fake_exe_stub(td_path / ".local" / "bin", "codex")

            # Hermetic env requires explicit CODEX_BIN (never escapes along PATH or ~/.local/bin)
            self.assertEqual(find_codex_bin({"CODEX_BIN": str(fake_bin), "HOME": str(td_path)}), str(fake_bin))
            self.assertIsNone(find_codex_bin({"HOME": str(td_path), "PATH": str(td_path)}))
            self.assertIsNone(find_codex_bin({"HOME": str(td_path), "PATH": ""}))
            self.assertIsNone(find_codex_bin({"CODEX_BIN": "~/codex", "PATH": ""}))
            self.assertIsNone(find_codex_bin({"PATH": ""}))
            # Non-hermetic (host) env still resolves via PATH and ~/.local/bin
            with (
                mock.patch("agent_voice_input.config.is_hermetic_env", return_value=False),
                mock.patch("agent_voice_input.local_cli._discover_windows_store_codex_candidates", return_value=[]),
            ):
                self.assertEqual(find_codex_bin({"HOME": str(td_path), "PATH": str(td_path)}), str(fake_bin))
                self.assertEqual(find_codex_bin({"HOME": str(td_path), "PATH": ""}), str(local_bin))

    def test_needs_auto_probe_select_and_explain_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            env = {"HOME": str(td_path), "PATH": "", "DEEPSEEK_API_KEY": "test-deepseek-key"}
            creds = resolve_credentials(Config(), env)
            clean_oauth = {"exists": False, "status": "not_configured", "connected": False}
            locked_oauth = {"exists": True, "status": "reauth_required", "connected": False}
            connected_oauth = {"exists": True, "status": "connected", "connected": True, "permissions_ok": True}

            # needs_codex_cli_auto_probe
            self.assertTrue(needs_codex_cli_auto_probe(Config(), env, clean_oauth))
            self.assertFalse(needs_codex_cli_auto_probe(Config(), env, locked_oauth))
            self.assertFalse(needs_codex_cli_auto_probe(Config(), env, connected_oauth))
            self.assertFalse(
                needs_codex_cli_auto_probe(Config(refiner=RefinerConfig(provider="deepseek")), env, clean_oauth)
            )
            self.assertFalse(
                needs_codex_cli_auto_probe(
                    Config(refiner=RefinerConfig(provider="auto", base_url="https://api.openai.com/v1")),
                    env,
                    clean_oauth,
                )
            )
            self.assertFalse(
                needs_codex_cli_auto_probe(
                    Config(refiner=RefinerConfig(provider="auto", api="responses")),
                    env,
                    clean_oauth,
                )
            )

            # select_refiner_provider default None preserves zero-subprocess paid-key fallback
            self.assertEqual(select_refiner_provider(Config(), creds, env, oauth_status=clean_oauth), "deepseek")
            self.assertEqual(
                select_refiner_provider(
                    Config(), creds, env, oauth_status=clean_oauth, codex_cli_status={"state": "chatgpt", "bin": "/b/codex"}
                ),
                "codex-cli",
            )
            self.assertEqual(
                select_refiner_provider(
                    Config(), creds, env, oauth_status=clean_oauth, codex_cli_status={"state": "error", "bin": "/b/codex"}
                ),
                "codex-cli",
            )
            for fallthrough_state in ("not_logged_in", "other_auth", "missing_cli", "skipped"):
                self.assertEqual(
                    select_refiner_provider(
                        Config(),
                        creds,
                        env,
                        oauth_status=clean_oauth,
                        codex_cli_status={"state": fallthrough_state, "bin": ""},
                    ),
                    "deepseek",
                )
            # OAuth beats codex-cli
            self.assertEqual(
                select_refiner_provider(
                    Config(),
                    creds,
                    env,
                    oauth_status=connected_oauth,
                    codex_cli_status={"state": "chatgpt", "bin": "/b/codex"},
                ),
                "chatgpt",
            )

            # explain_pipeline_selection: auto ready, auto fail-closed error, alternatives
            exp_auto_ok = explain_pipeline_selection(
                Config(),
                creds,
                env,
                oauth_status=clean_oauth,
                codex_cli_status={"state": "chatgpt", "bin": "/b/codex"},
            )
            self.assertEqual(exp_auto_ok["refiner"]["provider"], "codex-cli")
            self.assertTrue(exp_auto_ok["refiner"]["ready"])
            self.assertEqual(exp_auto_ok["refiner"]["codex_cli_state"], "chatgpt")
            self.assertEqual(exp_auto_ok["refiner"]["codex_cli_bin"], "/b/codex")
            self.assertIn("auto preferred local Codex CLI", exp_auto_ok["refiner"]["reason"])

            exp_auto_err = explain_pipeline_selection(
                Config(),
                creds,
                env,
                oauth_status=clean_oauth,
                codex_cli_status={"state": "error", "bin": "/b/codex"},
            )
            self.assertEqual(exp_auto_err["refiner"]["provider"], "codex-cli")
            self.assertFalse(exp_auto_err["refiner"]["ready"])
            self.assertIn("not falling back to paid API key", exp_auto_err["refiner"]["reason"])

            exp_alt = explain_pipeline_selection(
                Config(),
                creds,
                env,
                oauth_status=connected_oauth,
                codex_cli_status={"state": "chatgpt", "bin": "/b/codex"},
            )
            self.assertEqual(exp_alt["refiner"]["provider"], "chatgpt")
            self.assertIn("codex-cli", exp_alt["refiner"]["alternatives"])

            # explain_pipeline_selection: explicit codex-cli across all probe states + unprobed
            exp_cfg = Config(refiner=RefinerConfig(provider="codex-cli"))
            for state, expect_ready, needle in (
                ("chatgpt", True, "/b/codex"),
                ("missing_cli", False, "not found"),
                ("not_logged_in", False, "codex login"),
                ("other_auth", False, "not using ChatGPT"),
                ("skipped", False, "isolated env"),
                ("error", False, "status probe failed"),
            ):
                exp = explain_pipeline_selection(
                    exp_cfg,
                    creds,
                    env,
                    oauth_status=clean_oauth,
                    codex_cli_status={"state": state, "bin": "/b/codex" if state != "missing_cli" else ""},
                )
                self.assertEqual(exp["refiner"]["ready"], expect_ready)
                self.assertIn(needle, exp["refiner"]["reason"])

            exp_unprobed_missing = explain_pipeline_selection(exp_cfg, creds, env, oauth_status=clean_oauth)
            self.assertFalse(exp_unprobed_missing["refiner"]["ready"])
            self.assertEqual(exp_unprobed_missing["refiner"]["codex_cli_state"], "missing_cli")

            fake_bin = write_fake_exe_stub(td_path, "codex")
            exp_unprobed_ok = explain_pipeline_selection(
                exp_cfg, creds, {**env, "CODEX_BIN": str(fake_bin)}, oauth_status=clean_oauth
            )
            self.assertTrue(exp_unprobed_ok["refiner"]["ready"])
            self.assertEqual(exp_unprobed_ok["refiner"]["codex_cli_state"], "unprobed")

    def test_general_history_fingerprint_and_factory_zero_spawn(self) -> None:
        self.assertEqual(normalize_receiver_base_url("codex-cli"), "codex-app-server")
        fp = compute_receiver_fingerprint(provider="codex-cli")
        expected = "sha256:" + hashlib.sha256(
            json.dumps(["v1", "codex-cli", "codex-app-server"], separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self.assertEqual(fp, expected)
        self.assertNotEqual(fp, compute_receiver_fingerprint(provider="agy"))
        self.assertNotEqual(
            fp,
            compute_receiver_fingerprint(provider="chatgpt", oauth_account_sub="acct-1"),
        )
        self.assertNotEqual(fp, compute_receiver_fingerprint(provider="openai"))

        with mock.patch("subprocess.Popen", side_effect=AssertionError("constructor must not spawn")):
            ref = create_refiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env={"HOME": "/tmp/iso-codex-none", "PATH": ""},
            )
            self.assertIsInstance(ref, CodexCliRefiner)
            ref.close()


class TestResolveCodexCliStatus(unittest.TestCase):
    def test_short_circuits_and_hermetic_skip_spawn_zero_subprocesses(self) -> None:
        with mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn")):
            # Non-auto / non-codex-cli
            self.assertIsNone(resolve_codex_cli_status(Config(refiner=RefinerConfig(provider="off")), {"HOME": "/tmp/x", "PATH": ""}))
            self.assertIsNone(resolve_codex_cli_status(Config(refiner=RefinerConfig(provider="deepseek")), {"HOME": "/tmp/x", "PATH": ""}))
            # Auto blocked by OAuth or explicit hints
            self.assertIsNone(
                resolve_codex_cli_status(
                    Config(),
                    {"HOME": "/tmp/x", "PATH": ""},
                    oauth_status={"exists": True, "status": "connected", "connected": True},
                )
            )
            self.assertIsNone(
                resolve_codex_cli_status(
                    Config(refiner=RefinerConfig(provider="auto", api="responses")),
                    {"HOME": "/tmp/x", "PATH": ""},
                    oauth_status={"exists": False},
                )
            )
            # Hermetic env without CODEX_BIN -> skipped
            st = resolve_codex_cli_status(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                {"HOME": "/tmp/hermetic-no-codex", "PATH": "/usr/bin:/bin"},
            )
            assert st is not None
            self.assertEqual(st["state"], "skipped")
            self.assertEqual(st["bin"], "")

            # Explicit nonexistent CODEX_BIN -> missing_cli
            missing_codex_bin = (
                str(Path(tempfile.gettempdir()) / "avi-nonexistent-codex-xyz" / "codex.exe")
                if os.name == "nt"
                else "/nonexistent/codex"
            )
            st_miss = resolve_codex_cli_status(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                {"HOME": "/tmp/hermetic-no-codex", "PATH": "", "CODEX_BIN": missing_codex_bin},
            )
            assert st_miss is not None
            self.assertEqual(st_miss["state"], "missing_cli")

    def test_login_status_branches_env_scrubbing_and_timeout_killpg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {
                "HOME": str(td_path),
                "PATH": "",
                "CODEX_BIN": str(fake_bin),
                "OPENAI_API_KEY": "test-openai-secret-val",
                "CODEX_API_KEY": "test-codex-secret-val",
                "OPENAI_BASE_URL": "https://proxy.example.test/v1",
                "BASH_ENV": "/tmp/evil.sh",
                "CODEX_HOME": str(td_path / "codex-home"),
            }
            cfg = Config(refiner=RefinerConfig(provider="codex-cli"))

            # 1. chatgpt
            st = resolve_codex_cli_status(cfg, env)
            assert st is not None
            self.assertEqual(st["state"], "chatgpt")
            self.assertEqual(st["bin"], str(fake_bin))

            # Verify child env stripped secrets while keeping CODEX_HOME
            logs = _read_log(log_path)
            env_keys = set(logs[-1]["env_keys"])  # type: ignore[arg-type]
            self.assertIn("CODEX_HOME", env_keys)
            for forbidden in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "BASH_ENV"):
                self.assertNotIn(forbidden, env_keys)

            # 2. not_logged_in
            cfg_path.write_text(json.dumps({"login_mode": "not_logged_in"}), encoding="utf-8")
            st2 = resolve_codex_cli_status(cfg, env)
            assert st2 is not None
            self.assertEqual(st2["state"], "not_logged_in")

            # 3. other_auth (API key, rc=0) — compatible with both 0.177.3 and legacy formats
            env_with_paid = {**env, "DEEPSEEK_API_KEY": "test-deepseek-key"}
            paid_creds = resolve_credentials(Config(), env_with_paid)
            clean_oauth = {"exists": False, "status": "not_configured", "connected": False}
            for ok_api_mode in ("api_key", "api_key_configured"):
                cfg_path.write_text(json.dumps({"login_mode": ok_api_mode}), encoding="utf-8")
                st3 = resolve_codex_cli_status(cfg, env)
                assert st3 is not None
                self.assertEqual(st3["state"], "other_auth", ok_api_mode)
                self.assertNotIn("test-prefix", st3["reason"])
                self.assertEqual(
                    select_refiner_provider(
                        Config(), paid_creds, env_with_paid, oauth_status=clean_oauth, codex_cli_status=st3
                    ),
                    "deepseek",
                )

            # 4. non-zero exit with "api key" error text, bad_rc_chatgpt & unexpected -> fail-closed error
            for bad_mode in ("api_key_missing_rc1", "bad_rc_chatgpt", "unexpected", "unknown"):
                cfg_path.write_text(json.dumps({"login_mode": bad_mode}), encoding="utf-8")
                st_bad = resolve_codex_cli_status(cfg, env)
                assert st_bad is not None
                self.assertEqual(st_bad["state"], "error", f"expected error for {bad_mode}")
                self.assertEqual(
                    select_refiner_provider(
                        Config(), paid_creds, env_with_paid, oauth_status=clean_oauth, codex_cli_status=st_bad
                    ),
                    "codex-cli",
                )

            # 5. timeout kills entire process group (including grandchild)
            before_hang_logs = len(_read_log(log_path))
            cfg_path.write_text(json.dumps({"login_mode": "hang"}), encoding="utf-8")
            st_tmo = resolve_codex_cli_status(cfg, env, timeout_sec=1.5)
            assert st_tmo is not None
            self.assertEqual(st_tmo["state"], "error")
            self.assertIn("timed out", st_tmo["reason"])
            hang_logs = [
                e for e in _read_log(log_path)[before_hang_logs:] if e.get("event") == "login_status"
            ]
            self.assertTrue(hang_logs, "expected hang probe to log login_status pid before timeout")
            hang_pid = int(hang_logs[-1]["pid"])  # type: ignore[arg-type]
            pg_deadline = time.monotonic() + 3.0
            while is_process_group_alive(hang_pid) and time.monotonic() < pg_deadline:
                time.sleep(0.01)
            self.assertFalse(is_process_group_alive(hang_pid))

            # 6. FileNotFoundError when codex_bin kwarg points to nonexistent path
            st_fnf = resolve_codex_cli_status(None, env, codex_bin=str(td_path / "missing-bin"))
            assert st_fnf is not None
            self.assertEqual(st_fnf["state"], "missing_cli")


class TestCodexCliHandshakeAndSecurity(unittest.TestCase):
    def test_child_env_and_model_catalog_helpers(self) -> None:
        child = _codex_child_env(
            {
                "HOME": "/tmp/h",
                "PATH": "/usr/bin",
                "CODEX_HOME": "/tmp/c",
                "LC_ALL": "C.UTF-8",
                "XDG_CONFIG_HOME": "/tmp/xdg",
                "OPENAI_API_KEY": "secret-a",
                "CODEX_API_KEY": "secret-b",
                "OPENAI_BASE_URL": "https://x.test",
                "OPENAI_ORG_ID": "org-1",
                "DEEPSEEK_API_KEY": "secret-c",
                "PYTHONSTARTUP": "/tmp/p.py",
            }
        )
        self.assertEqual(set(child.keys()), {"HOME", "PATH", "CODEX_HOME", "LC_ALL", "XDG_CONFIG_HOME"})

        catalog = _codex_parse_model_catalog(
            [
                {"model": "hidden-m", "hidden": True},
                {"model": "audio-only", "inputModalities": ["audio"]},
                {"model": "gpt-6-luna", "defaultReasoningEffort": "medium", "supportedReasoningEfforts": ["medium", "high"]},
                {"model": "gpt-6-luna", "defaultReasoningEffort": "low"},  # duplicate ignored
            ]
        )
        self.assertEqual([m.model for m in catalog], ["gpt-6-luna"])
        # Implicit fallback to gpt-6-luna, and lowest effort when "low" unsupported -> "medium"
        mod, eff = _codex_select_model_and_effort(
            catalog, "", model_explicit=False, requested_effort="", effort_explicit=False
        )
        self.assertEqual((mod, eff), ("gpt-6-luna", "medium"))
        # Explicit "default" uses model defaultReasoningEffort
        mod2, eff2 = _codex_select_model_and_effort(
            catalog, "GPT-6-LUNA", model_explicit=True, requested_effort="default", effort_explicit=True
        )
        self.assertEqual((mod2, eff2), ("gpt-6-luna", "medium"))

        # Implicit preference picks gpt-6.1-terra over gpt-6.2-sol and gpt-6-luna regardless of catalog order;
        # explicit refiner.model="gpt-6.2-sol" still matches exactly.
        full_catalog = _codex_parse_model_catalog(
            [
                {"model": "gpt-6.2-sol", "defaultReasoningEffort": "medium", "supportedReasoningEfforts": ["low", "medium"]},
                {"model": "gpt-6-luna", "defaultReasoningEffort": "low", "supportedReasoningEfforts": ["low", "medium"]},
                {"model": "gpt-6.1-terra", "defaultReasoningEffort": "medium", "supportedReasoningEfforts": ["low", "medium"]},
            ]
        )
        self.assertEqual(
            _codex_select_model_and_effort(
                full_catalog, "", model_explicit=False, requested_effort="", effort_explicit=False
            ),
            ("gpt-6.1-terra", "low"),
        )
        self.assertEqual(
            _codex_select_model_and_effort(
                full_catalog, "gpt-6.2-sol", model_explicit=True, requested_effort="", effort_explicit=False
            ),
            ("gpt-6.2-sol", "low"),
        )
        # Missing gpt-6.1-terra falls back implicitly to gpt-6-luna (not gpt-6.2-sol)
        fallback_catalog = _codex_parse_model_catalog(
            [
                {"model": "gpt-6.2-sol", "supportedReasoningEfforts": ["low", "medium"]},
                {"model": "gpt-6-luna", "supportedReasoningEfforts": ["low", "medium"]},
            ]
        )
        self.assertEqual(
            _codex_select_model_and_effort(
                fallback_catalog, "", model_explicit=False, requested_effort="", effort_explicit=False
            ),
            ("gpt-6-luna", "low"),
        )

    def test_full_handshake_mcp_disable_pagination_and_zero_service_tier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "mcp_servers": {"plain_mcp": {}, "my-dash-mcp": {}, "dotted.name.mcp": {}},
                    "layer_mcp_servers": [{"layer.extra-mcp": {}}],
                    "models_pages": [
                        {
                            "data": [
                                {"id": "hidden-x", "model": "hidden-x", "hidden": True},
                                {
                                    "id": "gpt-6.3-astra",
                                    "model": "gpt-6.3-astra",
                                    "isDefault": True,
                                    "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
                                },
                            ],
                            "nextCursor": "1",
                        },
                        {
                            "data": [
                                {
                                    "id": "gpt-6-luna",
                                    "model": "gpt-6-luna",
                                    "defaultReasoningEffort": "low",
                                    "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "medium"}],
                                }
                            ],
                            "nextCursor": None,
                        },
                    ],
                },
            )
            env = {
                "HOME": str(td_path),
                "PATH": "",
                "CODEX_BIN": str(fake_bin),
                "OPENAI_API_KEY": "test-key-must-not-leak",
                "CODEX_API_KEY": "test-codex-key-must-not-leak",
                "OPENAI_BASE_URL": "https://blocked.example.test/v1",
            }
            cfg = Config(refiner=RefinerConfig(provider="codex-cli"))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("hello world draft", session_key="sess-1")
                self.assertEqual(res.used_fallback, "")
                # Implicit fallback from missing gpt-6.1-terra -> gpt-6-luna
                self.assertEqual(res.model, "gpt-6-luna")
                self.assertEqual(res.text, "Cleaned reply 1.")
                # Usage read from last (1200), NEVER total (999999)
                self.assertEqual(res.input_tokens, 1200)
                self.assertEqual(res.output_tokens, 24)
            finally:
                ref.close()

            events = _read_log(log_path)
            _assert_no_service_tier(self, events)

            spawn_ev = next(e for e in events if e["event"] == "spawn")
            argv = spawn_ev["argv"]
            self.assertIn("--listen", argv)
            self.assertIn("stdio://", argv)
            self.assertIn('model_provider="openai"', argv)
            self.assertIn("project_doc_max_bytes=0", argv)
            self.assertIn("notify=[]", argv)
            notify_pairs = [
                (argv[i], argv[i + 1]) for i in range(len(argv) - 1) if argv[i] == "-c"
            ]
            self.assertIn(("-c", "notify=[]"), notify_pairs)
            for feat in _CODEX_DISABLED_FEATURES:
                self.assertIn(f"features.{feat}=false", argv)
            ts_ev = next(e for e in events if e["event"] == "rpc" and e["method"] == "thread/start")
            self.assertEqual(ts_ev["params"]["config"]["notify"], [])
            # Isolated empty 0700 workdir
            cwd_path = Path(str(spawn_ev["cwd"]))
            self.assertEqual(cwd_path.name, "empty")
            self.assertEqual(list(cwd_path.iterdir()), [])
            assert_private_dir_mode(self, cwd_path, 0o700)
            # Scrubbed env
            env_keys = set(spawn_ev["env_keys"])  # type: ignore[arg-type]
            for forbidden in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
                self.assertNotIn(forbidden, env_keys)

            rpc_methods = [e["method"] for e in events if e["event"] == "rpc"]
            self.assertEqual(
                rpc_methods[:7],
                ["initialize", "initialized", "account/read", "config/read", "model/list", "model/list", "thread/start"],
            )
            init_params = next(e["params"] for e in events if e.get("method") == "initialize")
            self.assertFalse(init_params["capabilities"]["experimentalApi"])
            self.assertIn("item/agentMessage/delta", init_params["capabilities"]["optOutNotificationMethods"])

            ts_params = next(e["params"] for e in events if e.get("method") == "thread/start")
            self.assertTrue(ts_params["ephemeral"])
            self.assertEqual(ts_params["modelProvider"], "openai")
            self.assertEqual(ts_params["approvalPolicy"], "never")
            self.assertEqual(ts_params["sandbox"], "read-only")
            self.assertIn("CRITICAL OVERRIDE", ts_params["baseInstructions"])
            self.assertIn("AGENTS.md", ts_params["developerInstructions"])
            self.assertEqual(
                ts_params["config"]["mcp_servers"],
                {
                    "dotted.name.mcp": {"enabled": False},
                    "layer.extra-mcp": {"enabled": False},
                    "my-dash-mcp": {"enabled": False},
                    "plain_mcp": {"enabled": False},
                },
            )

    def test_handshake_gates_reject_bad_auth_config_and_models(self) -> None:
        cases = [
            ({"account_type": "none"}, RefinerConfig(provider="codex-cli"), "not logged in"),
            ({"account_type": "apiKey"}, RefinerConfig(provider="codex-cli"), "API key"),
            ({"account_type": "amazonBedrock"}, RefinerConfig(provider="codex-cli"), "amazonBedrock"),
            ({"openai_base_url": "https://proxy.example.test/v1"}, RefinerConfig(provider="codex-cli"), "openai_base_url"),
            ({"model_provider": "custom-gw"}, RefinerConfig(provider="codex-cli"), "non-openai model_provider"),
            ({"thread_start_provider": "custom-gw"}, RefinerConfig(provider="codex-cli"), "unexpected modelProvider"),
            (
                {},
                RefinerConfig(provider="codex-cli", model="nonexistent-model"),
                "unknown codex-cli model",
            ),
            (
                {},
                RefinerConfig(provider="codex-cli", effort="none"),
                "does not accept effort",
            ),
            (
                {
                    "models_pages": [
                        {
                            "data": [
                                {
                                    "id": "gpt-6.3-astra",
                                    "model": "gpt-6.3-astra",
                                    "isDefault": True,
                                    "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
                                }
                            ],
                            "nextCursor": None,
                        }
                    ]
                },
                RefinerConfig(provider="codex-cli"),
                "default models",
            ),
        ]
        for fake_cfg, ref_cfg, needle in cases:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_p, log_path = _make_fake_codex(td_path, fake_cfg)
                ref = CodexCliRefiner(
                    Config(refiner=ref_cfg),
                    env={"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)},
                    runtime_dir=td_path / "rt",
                )
                try:
                    res = ref.refine("draft text", session_key="s-gate")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertIn(needle, res.warning)
                    events = _read_log(log_path)
                    # Non-retryable: single spawn, never entered turn/start
                    self.assertEqual(sum(1 for e in events if e["event"] == "spawn"), 1)
                    self.assertEqual(sum(1 for e in events if e.get("method") == "turn/start"), 0)
                finally:
                    ref.close()


class TestCodexCliThreadReuseAndLifecycle(unittest.TestCase):
    def test_cold_warm_delta_20_turn_and_120k_token_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "last_input_tokens_by_turn": {
                        "1": 2000,
                        "2": 125000,  # exceeds 120K -> turn 3 must cold rebuild
                        "3": 3000,
                    }
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", session_max_turns=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                # Turn 1: cold
                r1 = ref.refine("draft 1", session_key="s1", fallback_context="[Speaker] line1")
                self.assertEqual(r1.used_fallback, "")
                # Turn 2: warm incremental delta on same thread
                r2 = ref.refine("draft 2", session_key="s1", fallback_context="[Speaker] line1\n[Speaker] line2")
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.cached_input_tokens, 900)
                # Turn 3: hits both session_max_turns=2 AND 125K > 120K -> cold rebuild + unsubscribes old thread
                r3 = ref.refine("draft 3", session_key="s1", fallback_context="[Speaker] line1\n[Speaker] line2\n[Speaker] line3")
                self.assertEqual(r3.used_fallback, "")
            finally:
                ref.close()

            events = _read_log(log_path)
            _assert_no_service_tier(self, events)
            self.assertEqual(sum(1 for e in events if e["event"] == "spawn"), 1)
            ts_calls = [e for e in events if e.get("method") == "thread/start"]
            turn_calls = [e for e in events if e.get("method") == "turn/start"]
            unsub_calls = [e for e in events if e.get("method") == "thread/unsubscribe"]
            self.assertEqual(len(ts_calls), 2)
            self.assertEqual(len(turn_calls), 3)
            # Turn 1 and Turn 2 share thr-1-1; Turn 3 uses thr-1-2
            self.assertEqual(turn_calls[0]["params"]["threadId"], "thr-1-1")
            self.assertEqual(turn_calls[1]["params"]["threadId"], "thr-1-1")
            self.assertEqual(turn_calls[2]["params"]["threadId"], "thr-1-2")
            # Warm turn 2 sends only incremental delta, not line1
            t2_text = turn_calls[1]["params"]["input"][0]["text"]
            self.assertIn("line2", t2_text)
            self.assertNotIn("line1", t2_text)
            # Old thread unsubscribed on rollover
            self.assertTrue(any(e["params"]["threadId"] == "thr-1-1" for e in unsub_calls))

            # Also verify 120K threshold triggers rollover even when session_max_turns=0 (default 20)
            cfg_path.write_text(
                json.dumps({"last_input_tokens_by_turn": {"1": 120000, "2": 1000}}),
                encoding="utf-8",
            )
            log_path.unlink(missing_ok=True)
            (td_path / "fake_codex_state.json").unlink(missing_ok=True)
            ref2 = CodexCliRefiner(Config(refiner=RefinerConfig(provider="codex-cli")), env=env, runtime_dir=td_path / "rt")
            try:
                ref2.refine("d1", session_key="tok-s")
                ref2.refine("d2", session_key="tok-s")
            finally:
                ref2.close()
            ev2 = _read_log(log_path)
            self.assertEqual(sum(1 for e in ev2 if e.get("method") == "thread/start"), 2)
            self.assertEqual(sum(1 for e in ev2 if e.get("method") == "thread/unsubscribe"), 1)

    def test_general_mode_thread_policy_and_eviction_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_p, log_path = _make_fake_codex(td_path, {})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}

            # 1. Disabled general_history -> disposable ephemeral thread unsubscribed after each turn
            ref_off = CodexCliRefiner(
                Config(
                    refiner=RefinerConfig(
                        provider="codex-cli",
                        general_history=GeneralHistoryConfig(enabled=False),
                    )
                ),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                ref_off.refine("hi 1", mode="general")
                ref_off.refine("hi 2", mode="general")
            finally:
                ref_off.close()
            ev_off = _read_log(log_path)
            self.assertEqual(sum(1 for e in ev_off if e.get("method") == "thread/start"), 2)
            self.assertEqual(sum(1 for e in ev_off if e.get("method") == "thread/unsubscribe"), 2)

            # 2. Enabled global general_history with personal history -> reuses single thread, rebuilds on eviction_epoch
            log_path.unlink(missing_ok=True)
            (td_path / "fake_codex_state.json").unlink(missing_ok=True)
            cfg_gh = Config(
                refiner=RefinerConfig(
                    provider="codex-cli",
                    general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                )
            )
            ref_gh = CodexCliRefiner(cfg_gh, env=env, runtime_dir=td_path / "rt")
            try:
                ref_gh.refine(
                    "draft a",
                    mode="general",
                    general_history=("[12-15 10:00 Notes] first item",),
                    general_history_eviction_epoch=0,
                )
                ref_gh.refine(
                    "draft b",
                    mode="general",
                    general_history=("[12-15 10:00 Notes] first item\n\n[12-15 10:01 Notes] second item",),
                    general_history_eviction_epoch=0,
                )
                # Eviction epoch bumps -> cold rebuild even if text matches
                ref_gh.refine(
                    "draft c",
                    mode="general",
                    general_history=("[12-15 10:00 Notes] first item\n\n[12-15 10:01 Notes] second item",),
                    general_history_eviction_epoch=1,
                )
            finally:
                ref_gh.close()
            ev_gh = _read_log(log_path)
            turn_calls = [e for e in ev_gh if e.get("method") == "turn/start"]
            self.assertEqual(turn_calls[0]["params"]["threadId"], turn_calls[1]["params"]["threadId"])
            self.assertNotEqual(turn_calls[1]["params"]["threadId"], turn_calls[2]["params"]["threadId"])
            self.assertIn("second item", turn_calls[1]["params"]["input"][0]["text"])
            self.assertNotIn("first item", turn_calls[1]["params"]["input"][0]["text"])

    def test_worker_rotation_account_switch_echo_backfill_and_idle_reaper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(
                td_path,
                {"user_id_by_spawn": {"1": "acct-alpha", "2": "acct-beta"}},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            # Rotate after 2 created threads; keep wide idle TTL for normal turns, then tighten only for idle reap
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env=env,
                runtime_dir=td_path / "rt",
                idle_ttl_sec=60.0,
                max_threads_per_worker=2,
            )
            try:
                # 2 distinct sessions -> 2 threads created -> worker rotates cleanly after turn 2
                ref.refine("t1", session_key="k1")
                ref.refine("t2", session_key="k2")
                # Turn 3 spawns worker #2 with different userId -> clears _threads pool!
                ref.refine("t3", session_key="k1")
                self.assertEqual(list(ref._threads.keys()), [("k1", "agent")])

                # Verify production path kept worker #2 alive and armed _idle_timer automatically before
                # tightening idle_ttl_sec strictly for the reap phase.
                spawn_pids = [int(e["pid"]) for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawn_pids), 2)
                with ref._state_lock:
                    self.assertIsNotNone(ref._worker)
                    assert ref._worker is not None
                    self.assertTrue(ref._worker.is_alive())
                    self.assertEqual(ref._worker.proc.pid, spawn_pids[-1])
                    self.assertIsNotNone(ref._idle_timer)
                    assert ref._idle_timer is not None
                    self.assertTrue(ref._idle_timer.is_alive())
                    ref._idle_ttl_sec = 0.2
                    self.assertTrue(ref._arm_idle_timer_locked())
                try:
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and is_process_group_alive(spawn_pids[-1]):
                        time.sleep(0.02)
                    self.assertFalse(is_process_group_alive(spawn_pids[-1]))
                finally:
                    with ref._state_lock:
                        ref._idle_ttl_sec = 60.0

                # Echo rejection & draft_backfilled must NOT commit slot and must unsubscribe
                cfg_path.write_text(json.dumps({"turn_behavior": "echo_protocol"}), encoding="utf-8")
                r_echo = ref.refine("real draft", session_key="k-echo")
                self.assertEqual(r_echo.used_fallback, "asr_draft")
                self.assertEqual(ref._threads[("k-echo", "agent")].thread_id, "")

                cfg_path.write_text(json.dumps({"turn_behavior": "backfill_empty"}), encoding="utf-8")
                r_bf = ref.refine("keep me", session_key="k-bf")
                self.assertTrue(r_bf.draft_backfilled)
                self.assertEqual(r_bf.text, "keep me")
                self.assertEqual(ref._threads[("k-bf", "agent")].thread_id, "")
            finally:
                ref.close()

    def test_prewarm_evict_and_lru_eviction_unsubscribe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_p, log_path = _make_fake_codex(td_path, {})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                ref.prepare_session()
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl:
                    with ref._state_lock:
                        if ref._worker is not None and ref._worker.handshake_done and not ref._worker_busy:
                            break
                    time.sleep(0.02)
                with ref._state_lock:
                    self.assertIsNotNone(ref._worker)
                    assert ref._worker is not None
                    prewarm_pid = ref._worker.proc.pid
                # Prewarm does handshake ONLY (0 thread/start)
                self.assertEqual(sum(1 for e in _read_log(log_path) if e.get("method") == "thread/start"), 0)

                # Evict detaches prewarmed worker immediately and reaps process asynchronously
                self.assertEqual(ref.evict_connections(), 1)
                self.assertEqual(ref.evict_connections(), 0)
                reap_dl = time.monotonic() + 3.0
                while is_process_group_alive(prewarm_pid) and time.monotonic() < reap_dl:
                    time.sleep(0.02)
                self.assertFalse(is_process_group_alive(prewarm_pid))

                # Trigger LRU eviction (> 32 entries) and confirm queued unsubscribe drains on next turn
                ref.refine("seed", session_key="slot-0")
                with ref._threads_lock:
                    w_epoch = ref._threads[("slot-0", "agent")].worker_epoch
                for i in range(1, 35):
                    st = ref._get_thread_state((f"slot-{i}", "agent"))
                    st.thread_id = f"fake-tid-{i}"
                    st.worker_epoch = w_epoch
                ref.refine("drain", session_key="slot-35")
                unsub_tids = {
                    e["params"]["threadId"]
                    for e in _read_log(log_path)
                    if e.get("method") == "thread/unsubscribe"
                }
                self.assertIn("thr-2-1", unsub_tids)
            finally:
                ref.close()


class TestCodexCliSentinelsCancelAndProbe(unittest.TestCase):
    def test_codex_find_disallowed_tool_item_fail_closed_matrix(self) -> None:
        # Allowed shapes: whitelisted item types and turn/completed with omitted, None, or empty items
        allowed_msgs: list[dict[str, object]] = [
            {"method": 123, "params": {}},
            {"method": "other/event", "params": {"item": "ignored"}},
            {"method": "item/started", "params": {"item": {"type": "userMessage"}}},
            {"method": "item/completed", "params": {"item": {"type": "agentMessage"}}},
            {"method": "item/completed", "params": {"item": {"type": "reasoning"}}},
            {"method": "turn/completed", "params": {"turn": {"id": "t1", "status": "completed"}}},
            {"method": "turn/completed", "params": {"turn": {"id": "t1", "items": None}}},
            {"method": "turn/completed", "params": {"turn": {"id": "t1", "items": []}}},
            {
                "method": "turn/completed",
                "params": {
                    "turn": {
                        "id": "t1",
                        "items": [{"type": "userMessage"}, {"type": "reasoning"}, {"type": "agentMessage"}],
                    }
                },
            },
        ]
        for msg in allowed_msgs:
            with self.subTest(allowed=msg):
                self.assertIsNone(_codex_find_disallowed_tool_item(msg))

        # Blocked shapes: malformed params/turn/item/items, non-str/empty/unknown types
        blocked_cases: list[tuple[dict[str, object], str]] = [
            ({"method": "item/started", "params": None}, "malformed_params"),
            ({"method": "item/completed", "params": "bad"}, "malformed_params"),
            ({"method": "item/started", "params": {}}, "malformed_item"),
            ({"method": "item/started", "params": {"item": None}}, "malformed_item"),
            ({"method": "item/started", "params": {"item": "raw"}}, "malformed_item"),
            ({"method": "item/completed", "params": {"item": []}}, "malformed_item"),
            ({"method": "item/completed", "params": {"item": 123}}, "malformed_item"),
            ({"method": "item/started", "params": {"item": {}}}, "invalid_item_type"),
            ({"method": "item/started", "params": {"item": {"type": None}}}, "invalid_item_type"),
            ({"method": "item/started", "params": {"item": {"type": 0}}}, "invalid_item_type"),
            ({"method": "item/completed", "params": {"item": {"type": False}}}, "invalid_item_type"),
            ({"method": "item/completed", "params": {"item": {"type": []}}}, "invalid_item_type"),
            ({"method": "item/started", "params": {"item": {"type": ""}}}, "empty_item_type"),
            ({"method": "item/completed", "params": {"item": {"type": "   "}}}, "empty_item_type"),
            ({"method": "item/started", "params": {"item": {"type": "commandExecution"}}}, "commandExecution"),
            ({"method": "turn/completed", "params": None}, "malformed_params"),
            ({"method": "turn/completed", "params": {}}, "malformed_turn"),
            ({"method": "turn/completed", "params": {"turn": "bad"}}, "malformed_turn"),
            ({"method": "turn/completed", "params": {"turn": {"items": "bad"}}}, "malformed_items"),
            ({"method": "turn/completed", "params": {"turn": {"items": b"bad"}}}, "malformed_items"),
            ({"method": "turn/completed", "params": {"turn": {"items": {}}}}, "malformed_items"),
            ({"method": "turn/completed", "params": {"turn": {"items": 42}}}, "malformed_items"),
            (
                {"method": "turn/completed", "params": {"turn": {"items": [{"type": "agentMessage"}, "bad"]}}},
                "malformed_item",
            ),
            (
                {"method": "turn/completed", "params": {"turn": {"items": [{"type": "agentMessage"}, {"type": 1}]}}},
                "invalid_item_type",
            ),
            (
                {"method": "turn/completed", "params": {"turn": {"items": [{"type": "   "}]}}},
                "empty_item_type",
            ),
            (
                {"method": "turn/completed", "params": {"turn": {"items": [{"type": "mcpToolCall"}]}}},
                "mcpToolCall",
            ),
        ]
        for msg, expected in blocked_cases:
            with self.subTest(blocked=msg):
                got = _codex_find_disallowed_tool_item(msg)
                self.assertEqual(got, expected)
                assert got is not None
                self.assertIsNotNone(_CODEX_SAFE_TOKEN_RE.match(got))

        # Three-state scope attribution helper:
        # - "other": explicit valid non-empty string ID belonging to another thread/turn -> skip
        # - "invalid": explicit malformed/empty/whitespace ID or non-Mapping params/turn -> check tool sentinel only, never consume text/completion
        # - "match": omitted/None or matching active IDs -> consume normally
        for msg, exp_status in (
            ({"method": "item/started", "params": {"threadId": "thr-other", "turnId": "turn-1"}}, "other"),
            ({"method": "item/started", "params": {"threadId": "thr-1", "turnId": "turn-other"}}, "other"),
            ({"method": "item/started", "params": {"threadId": "thr-other", "turnId": 7}}, "other"),
            ({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": "turn-other"}}}, "other"),
            ({"method": "turn/completed", "params": {"threadId": "thr-other", "turn": "bad"}}, "other"),
            ({"method": "item/started", "params": {"threadId": "thr-1", "turnId": "turn-1"}}, "match"),
            ({"method": "item/started", "params": {}}, "match"),
            ({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"status": "completed"}}}, "match"),
            ({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": None}}}, "match"),
            ({"method": "item/started", "params": {"threadId": ["t"], "turnId": "turn-1"}}, "invalid"),
            ({"method": "item/started", "params": {"threadId": "thr-1", "turnId": 7}}, "invalid"),
            ({"method": "item/started", "params": {"threadId": "   ", "turnId": "   "}}, "invalid"),
            ({"method": "item/started", "params": {"threadId": "", "turnId": "turn-1"}}, "invalid"),
            ({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": {"bad": 1}}}}, "invalid"),
            ({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": "bad"}}, "invalid"),
            ({"method": "item/started", "params": "bad"}, "invalid"),
            ({"method": 123, "params": {"threadId": "thr-other"}}, "invalid"),
        ):
            with self.subTest(scope_msg=msg):
                self.assertEqual(
                    _codex_scope_status(msg, active_thread_id="thr-1", active_turn_id="turn-1"),
                    exp_status,
                )

    def test_tool_sentinels_and_server_reverse_request_fail_closed(self) -> None:
        for beh, needle in (
            ("tool_started", "disallowed tool item"),
            ("tool_completed", "disallowed tool item"),
            ("tool_in_turn_completed", "disallowed tool item"),
            ("item_malformed_str", "disallowed tool item"),
            ("item_empty_type", "disallowed tool item"),
            ("tool_invalid_scope_ids", "disallowed tool item"),
            ("tool_whitespace_turn_id", "disallowed tool item"),
            ("invalid_scope_turn_completed_then_tool", "disallowed tool item"),
            ("server_request", "rejected server request"),
        ):
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_p, log_path = _make_fake_codex(td_path, {"turn_behavior": beh})
                ref = CodexCliRefiner(
                    Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2)),
                    env={"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)},
                    runtime_dir=td_path / "rt",
                )
                try:
                    res = ref.refine("run ls please", session_key="s-tool")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertEqual(res.retries, 0)
                    self.assertIn(needle, res.warning)
                    events = _read_log(log_path)
                    # Non-retryable: only 1 spawn, worker discarded and killed
                    self.assertEqual(sum(1 for e in events if e["event"] == "spawn"), 1)
                    pid = int(next(e["pid"] for e in events if e["event"] == "spawn"))  # type: ignore[arg-type]
                    self.assertFalse(is_process_group_alive(pid))
                finally:
                    ref.close()

        # Non-tool event with invalid scope IDs (e.g. agentMessage with threadId=["x"], turnId=7)
        # must never be merged into the active turn's output text.
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_p, _log_path = _make_fake_codex(
                td_path, {"turn_behavior": "invalid_scope_non_tool_ignored"}
            )
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env={"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)},
                runtime_dir=td_path / "rt",
            )
            try:
                res = ref.refine("draft text", session_key="s-inv-msg")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "clean output")
                self.assertNotIn("POISON_TEXT", res.text)
            finally:
                ref.close()

        # Malformed item or invalid-scope tool item during cancel grace window must emergency-kill
        # the worker even when immediately followed by a valid interrupted turn/completed.
        for grace_beh in ("slow_interrupt_malformed_item", "slow_interrupt_invalid_scope_tool"):
            with self.subTest(grace_beh=grace_beh), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_p, log_path = _make_fake_codex(
                    td_path, {"turn_behavior": grace_beh}
                )
                ref = CodexCliRefiner(
                    Config(refiner=RefinerConfig(provider="codex-cli")),
                    env={"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)},
                    runtime_dir=td_path / "rt",
                )
                try:
                    res, entered_loop = self._refine_and_cancel_in_turn_loop(
                        ref, "grace malformed", session_key="s-grace-bad", cancel_reason="user_cancel"
                    )
                    self.assertTrue(entered_loop)
                    self.assertEqual(res.used_fallback, "user_cancel")
                    events = _read_log(log_path)
                    self.assertTrue(any(e.get("method") == "turn/interrupt" for e in events))
                    pid = int(next(e["pid"] for e in events if e["event"] == "spawn"))  # type: ignore[arg-type]
                    self.assertFalse(is_process_group_alive(pid))
                finally:
                    ref.close()

        # Malformed item explicitly addressed to another thread during cancel grace window is
        # skipped so a valid interrupted completion on the active turn keeps the worker alive.
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(
                td_path, {"turn_behavior": "slow_interrupt_other_thread_malformed"}
            )
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env={"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)},
                runtime_dir=td_path / "rt",
            )
            try:
                res, entered_loop = self._refine_and_cancel_in_turn_loop(
                    ref, "grace other thread", session_key="s-grace-other", cancel_reason="user_cancel"
                )
                self.assertTrue(entered_loop)
                self.assertEqual(res.used_fallback, "user_cancel")
                cfg_path.write_text(json.dumps({"turn_behavior": "ok"}), encoding="utf-8")
                res_next = ref.refine("follow up", session_key="s-grace-other")
                self.assertEqual(res_next.used_fallback, "")
                events = _read_log(log_path)
                self.assertTrue(any(e.get("method") == "turn/interrupt" for e in events))
                self.assertEqual(sum(1 for e in events if e["event"] == "spawn"), 1)
            finally:
                ref.close()

    def _refine_and_cancel_in_turn_loop(
        self,
        target_ref: CodexCliRefiner,
        draft: str,
        *,
        session_key: str,
        cancel_reason: str,
        sent_methods: list[str] | None = None,
    ) -> tuple[RefinerResult, bool]:
        import agent_voice_input.refiner_codex_cli as _codex_mod

        tok = CancelToken()
        turn_loop_entered = threading.Event()
        done_ev = threading.Event()
        orig_unwrap = _codex_mod._codex_unwrap_rpc
        orig_write = _CodexCliWorker._write_json_line
        wrapped_get_state: list[tuple[object, object]] = []

        def _spy_unwrap(resp: object, method: str) -> object:
            out = orig_unwrap(resp, method)  # type: ignore[arg-type]
            if method == "turn/start":
                w = target_ref._worker
                if w is not None and not wrapped_get_state:
                    orig_get = w.events.get

                    def _spy_events_get(*args: object, **kwargs: object) -> object:
                        # Fires at turn event loop entry, strictly AFTER active_turn_id is assigned.
                        w.events.get = orig_get
                        turn_loop_entered.set()
                        return orig_get(*args, **kwargs)  # type: ignore[arg-type]

                    w.events.get = _spy_events_get  # type: ignore[method-assign]
                    wrapped_get_state.append((w, orig_get))
            return out

        def _spy_write(
            worker_self: _CodexCliWorker,
            payload: object,
            *args: object,
            **kwargs: object,
        ) -> bool:
            if sent_methods is not None and isinstance(payload, dict):
                m = payload.get("method")
                if isinstance(m, str):
                    sent_methods.append(m)
            return orig_write(worker_self, payload, *args, **kwargs)  # type: ignore[arg-type]

        def _cancel_soon() -> None:
            dl = time.monotonic() + 5.0
            while not done_ev.is_set():
                if turn_loop_entered.wait(timeout=0.05):
                    tok.cancel(cancel_reason)
                    return
                if time.monotonic() >= dl:
                    return

        th = threading.Thread(target=_cancel_soon, daemon=True)
        th.start()
        try:
            with (
                mock.patch.object(_codex_mod, "_codex_unwrap_rpc", side_effect=_spy_unwrap),
                mock.patch.object(_CodexCliWorker, "_write_json_line", _spy_write),
            ):
                out_res = target_ref.refine(draft, session_key=session_key, cancel_token=tok)
        finally:
            done_ev.set()
            for w_obj, orig_get_fn in wrapped_get_state:
                w_obj.events.get = orig_get_fn  # type: ignore[attr-defined]
            th.join(timeout=3.0)
        self.assertFalse(th.is_alive())
        return out_res, turn_loop_entered.is_set()

    def test_cancel_graceful_interrupt_keeps_worker_and_timeout_escalates_killpg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # 1. Interruptible turn -> turn/interrupt + turn/completed(interrupted) -> worker kept alive!
            fake_bin, cfg_path, log_path = _make_fake_codex(
                td_path, {"turn_behavior": "slow_interruptible"}
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                r_cancel, entered_loop = self._refine_and_cancel_in_turn_loop(
                    ref, "slow draft", session_key="s-int", cancel_reason="user_cancel"
                )
                self.assertTrue(entered_loop)
                self.assertEqual(r_cancel.used_fallback, "user_cancel")

                # Worker survived! Switch to normal behavior and verify same PID reused.
                cfg_path.write_text(json.dumps({"turn_behavior": "ok"}), encoding="utf-8")
                r_next = ref.refine("next draft", session_key="s-int")
                self.assertEqual(r_next.used_fallback, "")
                events = _read_log(log_path)
                spawns = [e for e in events if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 1)
                self.assertTrue(any(e.get("method") == "turn/interrupt" for e in events))
                self.assertTrue(any(e.get("method") == "thread/unsubscribe" for e in events))
            finally:
                ref.close()

            # 2. Uninterruptible turn -> sends turn/interrupt, 500ms grace expires -> killpg destroys process group!
            cfg_path.write_text(json.dumps({"turn_behavior": "slow_uninterruptible"}), encoding="utf-8")
            log_path.unlink(missing_ok=True)
            (td_path / "fake_codex_state.json").unlink(missing_ok=True)
            ref2 = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                sent_methods: list[str] = []
                r_kill, entered_loop2 = self._refine_and_cancel_in_turn_loop(
                    ref2,
                    "stuck draft",
                    session_key="s-kill",
                    cancel_reason="cancelled",
                    sent_methods=sent_methods,
                )
                self.assertTrue(entered_loop2)
                self.assertEqual(r_kill.used_fallback, "cancelled")
                self.assertIn(
                    "turn/interrupt",
                    sent_methods,
                    "uninterruptible cancel must attempt graceful turn/interrupt before escalating to killpg",
                )
                ev2 = _read_log(log_path)
                killed_pid = int(ev2[0]["pid"])  # type: ignore[arg-type]
                self.assertFalse(is_process_group_alive(killed_pid))
            finally:
                ref2.close()

    def test_stale_session_abort_callback_does_not_kill_reused_worker_during_next_write(self) -> None:
        class _DeferredAbortCancelToken(CancelToken):
            def __init__(self) -> None:
                super().__init__()
                self.captured_cb: Any = None

            def register_abort(self, callback: Any) -> int:
                self.captured_cb = callback
                return 1

            def unregister_abort(self, hook_id: int) -> None:
                _ = hook_id

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, _log_path = _make_fake_codex(td_path, {"turn_behavior": "ok"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli", max_retries=1)),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                # Warm up a reusable worker.
                r0 = ref.refine("warmup draft", session_key="s-warm")
                self.assertEqual(r0.used_fallback, "")
                worker = ref._worker
                self.assertIsNotNone(worker)
                assert worker is not None
                self.assertTrue(worker.is_alive())

                # Request A: cancel deterministically right when turn/start returns inProgress,
                # deferring A's _on_abort callback so A exits cleanly while keeping the worker alive.
                cfg_path.write_text(json.dumps({"turn_behavior": "slow_interruptible"}), encoding="utf-8")
                tok_a = _DeferredAbortCancelToken()
                orig_get = worker.events.get
                cancelled_a = False

                def _get_and_cancel_a(*args: Any, **kwargs: Any) -> tuple[str, Any]:
                    nonlocal cancelled_a
                    ev = orig_get(*args, **kwargs)
                    if (
                        not cancelled_a
                        and ev[0] == "stdout"
                        and isinstance(ev[1], str)
                        and '"inProgress"' in ev[1]
                    ):
                        cancelled_a = True
                        tok_a.cancel("user_cancel")
                    return ev

                worker.events.get = _get_and_cancel_a  # type: ignore[method-assign]
                try:
                    r_a = ref.refine("request A", session_key="s-a", cancel_token=tok_a)
                finally:
                    worker.events.get = orig_get  # type: ignore[method-assign]

                self.assertEqual(r_a.used_fallback, "user_cancel")
                self.assertIs(ref._worker, worker)
                self.assertTrue(worker.is_alive())
                self.assertIsNotNone(tok_a.captured_cb)
                self.assertIsNone(worker.stdin_write_owner)

                # Request B: reuse the same worker with keep_thread=False so it writes
                # thread/unsubscribe while active_turn_id is already set; fire stale A's _on_abort
                # mid-write (must NOT abort), then fire B's own _on_abort (MUST abort).
                cfg_path.write_text(json.dumps({"turn_behavior": "ok"}), encoding="utf-8")
                tok_b = _DeferredAbortCancelToken()
                abort_calls = 0
                orig_abort = worker.abort

                def _spy_abort() -> None:
                    nonlocal abort_calls
                    abort_calls += 1
                    orig_abort()

                worker.abort = _spy_abort  # type: ignore[method-assign]

                real_os_write = os.write
                hook_ran = False
                stale_a_aborted: bool | None = None
                stale_a_worker_alive: bool | None = None
                own_b_aborted: bool | None = None

                def _wrapped_write(fd: int, buf: Any) -> int:
                    nonlocal hook_ran, stale_a_aborted, stale_a_worker_alive, own_b_aborted
                    raw = bytes(buf)
                    if not hook_ran and fd == worker.stdin_fd and b'"thread/unsubscribe"' in raw:
                        hook_ran = True
                        self.assertIsNotNone(worker.stdin_write_owner)
                        tok_a.captured_cb()
                        stale_a_aborted = abort_calls > 0
                        stale_a_worker_alive = worker.is_alive()
                        self.assertIsNotNone(tok_b.captured_cb)
                        tok_b.captured_cb()
                        own_b_aborted = abort_calls == 1
                    return real_os_write(fd, buf)

                with mock.patch("agent_voice_input.refiner_codex_cli.os.write", side_effect=_wrapped_write):
                    ref.refine("request B", session_key="", cancel_token=tok_b)

                self.assertTrue(hook_ran)
                self.assertIs(stale_a_aborted, False)
                self.assertIs(stale_a_worker_alive, True)
                self.assertIs(own_b_aborted, True)
                if os.name == "nt":
                    # Threaded StdinPipeWriter marks itself poisoned on mid-write abort
                    # so stdin_write_owner is intentionally kept non-None on the dead worker.
                    self.assertTrue(worker.stdin_writer.poisoned)
                    self.assertFalse(worker.is_alive())
                else:
                    self.assertIsNone(worker.stdin_write_owner)
            finally:
                ref.close()

    def test_turn_errors_reasoning_and_probe_ping_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {"plan_type": "prolite"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli", max_retries=1)),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                # 1. probe_ping(allow_inference=False): handshake only, zero inference turns
                st_no, _ms_no, detail_no = ref.probe_ping(allow_inference=False)
                self.assertEqual(st_no, "OK")
                self.assertIn("app-server handshake", detail_no)
                self.assertIn("ChatGPT plan=prolite", detail_no)
                self.assertIn("model=gpt-6.1-terra/low listed", detail_no)
                self.assertNotIn("hidden@example.test", detail_no)
                ev_no = _read_log(log_path)
                self.assertEqual(sum(1 for e in ev_no if e.get("method") == "turn/start"), 0)
                self.assertFalse(is_process_group_alive(int(ev_no[-1]["pid"])))  # type: ignore[arg-type]

                # 2. probe_ping(allow_inference=True): minimal live turn + clean exit
                log_path.unlink(missing_ok=True)
                st_live, _ms_live, detail_live = ref.probe_ping(allow_inference=True)
                self.assertEqual(st_live, "OK")
                self.assertIn("live inference verified: model=gpt-6.1-terra/low", detail_live)
                ev_live = _read_log(log_path)
                _assert_no_service_tier(self, ev_live)
                self.assertEqual(sum(1 for e in ev_live if e.get("method") == "turn/start"), 1)
                self.assertEqual(sum(1 for e in ev_live if e.get("method") == "thread/unsubscribe"), 1)
                self.assertFalse(is_process_group_alive(int(ev_live[-1]["pid"])))  # type: ignore[arg-type]

                # 3. probe_ping timeout & missing CLI
                cfg_path.write_text(json.dumps({"init_sleep_sec": 2.0}), encoding="utf-8")
                st_tmo, _, detail_tmo = ref.probe_ping(timeout_sec=0.15, allow_inference=False)
                self.assertEqual(st_tmo, "FAIL")
                self.assertIn("timed out", detail_tmo)

                ref_miss = CodexCliRefiner(
                    Config(refiner=RefinerConfig(provider="codex-cli")),
                    env={"HOME": str(td_path), "PATH": ""},
                    runtime_dir=td_path / "rt",
                )
                st_m, _, detail_m = ref_miss.probe_ping(allow_inference=False)
                self.assertEqual(st_m, "FAIL")
                self.assertIn("not found", detail_m)
                r_miss = ref_miss.refine("hello")
                self.assertEqual(r_miss.used_fallback, "asr_draft")
                self.assertIn("not found", r_miss.warning)
                ref_miss.close()

                # 4. Reasoning thought stats + turn failure classifications
                cfg_path.write_text(json.dumps({"turn_behavior": "reasoning"}), encoding="utf-8")
                r_reas = ref.refine("think draft", session_key="s-reas")
                self.assertEqual(r_reas.used_fallback, "")
                self.assertEqual(r_reas.thought_chunks, 1)
                self.assertEqual(r_reas.thought_chars, len("brief") + len("think"))

                for beh, needle in (
                    ("turn_failed_usage_limit", "usage limit"),
                    ("turn_failed_auth", "authentication failed"),
                    ("turn_failed_transient", "turn failed"),
                    ("empty_message", "empty agentMessage"),
                    ("eof_mid_turn", "EOF"),
                    ("exit_nonzero", "exited 4"),
                ):
                    cfg_path.write_text(json.dumps({"turn_behavior": beh}), encoding="utf-8")
                    r_err = ref.refine("err draft", session_key=f"s-{beh}")
                    self.assertEqual(r_err.used_fallback, "asr_draft")
                    self.assertIn(needle, r_err.warning)

                # 5. Single-hop passthrough & empty draft -> NoopRefiner
                r_sh = ref.refine(AsrResult("pass", "gemini", "m", 10, is_single_hop_refined=True))
                self.assertEqual(r_sh.used_fallback, "single_hop_passthrough")
                self.assertEqual(ref.refine("").text, "")
            finally:
                ref.close()

    def test_gpt_anti_compression_addendum_and_codex_anti_brevity_overrides(self) -> None:
        from agent_voice_input import prompts as prompts_mod
        from agent_voice_input import refiner_codex_cli as codex_cli_mod
        from agent_voice_input.refiner_core import resolve_refiner_prompt

        addendum = prompts_mod.GPT_ANTI_COMPRESSION_ADDENDUM
        self.assertIn("Long-monologue fidelity (light-touch copy-edit only):", addendum)
        self.assertIn("substantive hedges/qualifiers", addendum)
        self.assertIn("Rules 2-3", addendum)

        # Shared AGENT_MODE_GUIDANCE includes spoken symbol prefixes/extensions; shared prompts never include addendum
        self.assertIn("点 harness -> .harness, 斜杠 compact -> /compact, --force", prompts_mod.AGENT_MODE_GUIDANCE)
        self.assertIn("点 harness -> .harness, 斜杠 compact -> /compact, --force", prompts_mod.REFINER_SYSTEM_PROMPT)
        for shared_txt in (
            prompts_mod.REFINER_SYSTEM_PROMPT,
            prompts_mod.REFINER_GENERAL_SYSTEM_PROMPT,
            prompts_mod.REFINER_GENERAL_HISTORY_SYSTEM_PROMPT,
            prompts_mod.REFINER_TASK_REMINDER,
            resolve_refiner_prompt(None, mode="agent"),
            resolve_refiner_prompt(None, mode="general", has_personal_history=False),
            resolve_refiner_prompt(None, mode="general", has_personal_history=True),
        ):
            self.assertNotIn(addendum, shared_txt)
            self.assertNotIn("Long-monologue fidelity", shared_txt)

        # _CODEX_BASE_OVERRIDE and _CODEX_DEVELOPER_OVERRIDE nullify AGENTS.md brevity/summarizing in generic English
        for ov_name, ov_txt in (
            ("_CODEX_BASE_OVERRIDE", codex_cli_mod._CODEX_BASE_OVERRIDE),
            ("_CODEX_DEVELOPER_OVERRIDE", codex_cli_mod._CODEX_DEVELOPER_OVERRIDE),
        ):
            self.assertIn("AGENTS.md", ov_txt, ov_name)
            self.assertIn("brevity, conciseness, key-points-only", ov_txt, ov_name)
            self.assertIn("summarizing", ov_txt, ov_name)
            self.assertFalse(
                any("\u4e00" <= ch <= "\u9fff" for ch in ov_txt),
                f"{ov_name} must remain generic English without private Chinese phrases",
            )

        # Live CodexCliRefiner RPC checks: agent mounts addendum; general (w/ and w/o history) & probe_base do NOT
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_p, log_path = _make_fake_codex(td_path, {})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg_gh = Config(
                refiner=RefinerConfig(
                    provider="codex-cli",
                    general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                )
            )
            ref = CodexCliRefiner(cfg_gh, env=env, runtime_dir=td_path / "rt")
            try:
                r_agent = ref.refine("帮我改一下点 harness 下面的配置", mode="agent", session_key="sess-agent")
                self.assertEqual(r_agent.used_fallback, "")
                r_gen_plain = ref.refine("今天晚上一起吃饭吧", mode="general")
                self.assertEqual(r_gen_plain.used_fallback, "")
                r_gen_hist = ref.refine(
                    "顺便带上那份文档",
                    mode="general",
                    general_history=("[12-16 10:00 Notes] 刚才约好了晚饭",),
                )
                self.assertEqual(r_gen_hist.used_fallback, "")
                st_probe, _, _ = ref.probe_ping(allow_inference=True)
                self.assertEqual(st_probe, "OK")
            finally:
                ref.close()

            events = _read_log(log_path)
            ts_calls = [e["params"] for e in events if e.get("method") == "thread/start"]
            self.assertEqual(len(ts_calls), 4)
            ts_agent, ts_gen_plain, ts_gen_hist, ts_probe = ts_calls

            for params in (ts_agent, ts_gen_plain, ts_gen_hist):
                self.assertEqual(params["developerInstructions"], codex_cli_mod._CODEX_DEVELOPER_OVERRIDE_INLINE)
                self.assertIn(codex_cli_mod._CODEX_BASE_OVERRIDE_INLINE, params["baseInstructions"])
            self.assertEqual(ts_probe["developerInstructions"], codex_cli_mod._CODEX_DEVELOPER_OVERRIDE)
            self.assertIn(codex_cli_mod._CODEX_BASE_OVERRIDE, ts_probe["baseInstructions"])

            self.assertIn(addendum, ts_agent["baseInstructions"])
            self.assertIn("点 harness -> .harness", ts_agent["baseInstructions"])
            self.assertEqual(
                ts_agent["baseInstructions"],
                f"{resolve_refiner_prompt(cfg_gh, mode='agent').strip()}{addendum}{codex_cli_mod._CODEX_BASE_OVERRIDE_INLINE}",
            )

            self.assertNotIn(addendum, ts_gen_plain["baseInstructions"])
            self.assertNotIn("Long-monologue fidelity", ts_gen_plain["baseInstructions"])
            self.assertEqual(
                ts_gen_plain["baseInstructions"],
                f"{resolve_refiner_prompt(cfg_gh, mode='general', has_personal_history=False).strip()}{codex_cli_mod._CODEX_BASE_OVERRIDE_INLINE}",
            )

            self.assertIn("<personal_dictation_log>", ts_gen_hist["baseInstructions"])
            self.assertNotIn(addendum, ts_gen_hist["baseInstructions"])
            self.assertNotIn("Long-monologue fidelity", ts_gen_hist["baseInstructions"])
            self.assertEqual(
                ts_gen_hist["baseInstructions"],
                f"{resolve_refiner_prompt(cfg_gh, mode='general', has_personal_history=True).strip()}{codex_cli_mod._CODEX_BASE_OVERRIDE_INLINE}",
            )

            self.assertIn("probe responder", ts_probe["baseInstructions"])
            self.assertNotIn(addendum, ts_probe["baseInstructions"])
            self.assertNotIn("Long-monologue fidelity", ts_probe["baseInstructions"])


def _write_oauth_store_for_test(
    home: Path,
    *,
    status: str = "connected",
    access_token: str = "oauth-tok-test",
    account_sub: str = "sub-codex-step2",
    profile: str = "default",
    scope: str = "openid profile email offline_access chatgpt.tokens.use.direct",
    last_error: str = "",
) -> Path:
    from agent_voice_input.openai_oauth import STORE_FILENAME, STORE_VERSION

    auth_dir = home / ".agent-voice-input" / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    harden_private_path(auth_dir, mode=0o700, is_dir=True)
    store = auth_dir / STORE_FILENAME
    now = int(time.time())
    prof_entry: dict[str, object] = {
        "client_id": "app_testclient1234",
        "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
        "status": status,
        "access_token": access_token if status == "connected" else "",
        "refresh_token": "rt-test-token" if status == "connected" else "",
        "token_type": "Bearer",
        "scope": scope if status == "connected" else "",
        "expires_at": (now + 3600) if status == "connected" else 0,
        "earliest_refresh_at": (now + 1800) if status == "connected" else 0,
        "obtained_at": now - 60,
        "refreshed_at": now - 30,
        "account_sub": account_sub,
        "account_email": "user@example.com",
    }
    if last_error:
        prof_entry["last_error"] = last_error
    payload = {
        "version": STORE_VERSION,
        "active_profile": profile,
        "profiles": {profile: prof_entry},
    }
    store.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    harden_private_path(store, mode=0o600, is_dir=False)
    return store


class _MinimalStubPlatform:
    def get_foreground_window(self):
        from agent_voice_input.platform_common import ForegroundWindow

        return ForegroundWindow(0, "", "")

    def close(self, *, deadline: float | None = None) -> None:
        _ = deadline


class _MinimalStubAsr:
    provider_name = "dashscope"
    single_hop = False

    def transcribe(self, *_args, **_kwargs):
        return AsrResult("hello", "dashscope", "qwen3-asr-flash", 10)


class TestCodexCliStep2RoutingHotReloadAndCli(unittest.TestCase):
    def test_daemon_auto_startup_and_hot_reload_codex_cli_chatgpt_bidirectional(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.refiner_responses import OpenAIResponsesRefiner
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home = td_path / "home"
            rt = td_path / "rt"
            home.mkdir()
            rt.mkdir(mode=0o700)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {
                "HOME": str(home),
                "PATH": str(td_path),
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-dash-step2-1234",
                "DEEPSEEK_API_KEY": "sk-ds-step2-1234",
            }
            cfg = Config(
                refiner=RefinerConfig(
                    provider="auto",
                    general_history=GeneralHistoryConfig(enabled=True, persist="always"),
                )
            )
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_MinimalStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                tracker=tracker,
            )
            try:
                # 1. Startup auto picks codex-cli (over paid DEEPSEEK_API_KEY)
                self.assertEqual(daemon.resolved_refiner_provider, "codex-cli")
                self.assertIsInstance(daemon.refiner, CodexCliRefiner)
                self.assertTrue(daemon.active_pipeline["refiner"]["ready"])
                self.assertEqual(daemon.active_pipeline["refiner"]["provider"], "codex-cli")
                self.assertEqual(daemon.active_pipeline["refiner"]["codex_cli_state"], "chatgpt")

                # Start a real fake worker and persist a general_history snapshot
                daemon._startup_general_history_after_lock()
                assert daemon.general_history is not None
                old_hist = daemon.general_history
                old_hist.append("general utterance before login", process="Notes")
                daemon._on_general_history_committed(old_hist, daemon._general_history_gen)
                hist_file = home / ".agent-voice-input" / "general" / "history.json"
                self.assertTrue(hist_file.is_file())

                old_ref = daemon.refiner
                res = old_ref.refine("smoke draft", session_key="s-hot")
                self.assertEqual(res.used_fallback, "")
                spawns = [e for e in _read_log(log_path) if e.get("event") == "spawn"]
                self.assertTrue(spawns)
                worker_pid = int(spawns[-1]["pid"])
                self.assertGreater(worker_pid, 0)

                # 2. auth login -> hot-reload switches codex-cli -> chatgpt with ZERO subprocess probes,
                #    closes old CodexCliRefiner worker, freezes & clears GeneralHistoryStore + disk file.
                store_path = _write_oauth_store_for_test(
                    home,
                    status="connected",
                    access_token="oauth-v1-step2",
                    account_sub="sub-step2-a",
                )
                with mock.patch(
                    "agent_voice_input.refiner_codex_cli.subprocess.Popen",
                    side_effect=AssertionError("must not probe codex when chatgpt OAuth is connected"),
                ):
                    self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())

                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertIsInstance(daemon.refiner, OpenAIResponsesRefiner)
                self.assertTrue(daemon.active_pipeline["refiner"]["ready"])
                self.assertFalse(is_process_group_alive(worker_pid))
                self.assertTrue(old_hist.frozen)
                self.assertIsNot(daemon.general_history, old_hist)
                self.assertFalse(hist_file.exists())

                # Seed history under chatgpt before logout
                assert daemon.general_history is not None
                mid_hist = daemon.general_history
                mid_hist.append("general utterance under oauth", process="Notes")
                daemon._on_general_history_committed(mid_hist, daemon._general_history_gen)
                self.assertTrue(hist_file.is_file())

                # 3. auth logout -> re-probes codex login status once and switches back to codex-cli,
                #    freezing & clearing GeneralHistoryStore again.
                pre_probes = sum(1 for e in _read_log(log_path) if e.get("event") == "login_status")
                orig_ns = store_path.stat().st_mtime_ns
                _write_oauth_store_for_test(home, status="logged_out", account_sub="sub-step2-a")
                os.utime(store_path, ns=(orig_ns + 2_000_000_000, orig_ns + 2_000_000_000))
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())

                post_probes = sum(1 for e in _read_log(log_path) if e.get("event") == "login_status")
                self.assertEqual(post_probes, pre_probes + 1)
                self.assertEqual(daemon.resolved_refiner_provider, "codex-cli")
                self.assertIsInstance(daemon.refiner, CodexCliRefiner)
                self.assertTrue(daemon.active_pipeline["refiner"]["ready"])
                self.assertTrue(mid_hist.frozen)
                self.assertIsNot(daemon.general_history, mid_hist)
                self.assertFalse(hist_file.exists())

                # 4. auth login then logout when codex login status returns unexpected error ->
                #    fail-closed locks codex-cli (ready=False), never falls back to paid DEEPSEEK_API_KEY.
                ns2 = store_path.stat().st_mtime_ns
                _write_oauth_store_for_test(
                    home, status="connected", access_token="oauth-v2", account_sub="sub-step2-a"
                )
                os.utime(store_path, ns=(ns2 + 2_000_000_000, ns2 + 2_000_000_000))
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")

                cfg_path.write_text(json.dumps({"login_mode": "unexpected"}), encoding="utf-8")
                ns3 = store_path.stat().st_mtime_ns
                _write_oauth_store_for_test(home, status="logged_out", account_sub="sub-step2-a")
                os.utime(store_path, ns=(ns3 + 2_000_000_000, ns3 + 2_000_000_000))
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertEqual(daemon.resolved_refiner_provider, "codex-cli")
                self.assertFalse(daemon.active_pipeline["refiner"]["ready"])
            finally:
                daemon.close()

    def test_daemon_startup_fallthrough_on_api_key_fail_closed_on_error_and_explicit_lock(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home = td_path / "home"
            rt = td_path / "rt"
            home.mkdir()
            rt.mkdir(mode=0o700)
            fake_bin, cfg_path, _ = _make_fake_codex(td_path, {"login_mode": "api_key"})
            env = {
                "HOME": str(home),
                "PATH": str(td_path),
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-dash-1234",
                "DEEPSEEK_API_KEY": "sk-ds-1234",
            }
            # 1. api_key -> falls through to paid API key (deepseek)
            d_api = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="auto")),
                env=env,
                runtime_dir=rt,
                platform=_MinimalStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                tracker=SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False),
            )
            try:
                self.assertEqual(d_api.resolved_refiner_provider, "deepseek")
            finally:
                d_api.close()

            # 2. probe error -> fail-closed locks codex-cli (ready=False), never deepseek
            cfg_path.write_text(json.dumps({"login_mode": "unexpected"}), encoding="utf-8")
            d_err = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="auto")),
                env=env,
                runtime_dir=rt,
                platform=_MinimalStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                tracker=SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False),
            )
            try:
                self.assertEqual(d_err.resolved_refiner_provider, "codex-cli")
                self.assertFalse(d_err.active_pipeline["refiner"]["ready"])
            finally:
                d_err.close()

            # 3. explicit provider="codex-cli" disables OAuth hot-reload
            cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
            d_exp = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env=env,
                runtime_dir=rt,
                platform=_MinimalStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                tracker=SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False),
            )
            try:
                self.assertFalse(d_exp._oauth_hot_reload_enabled)
                self.assertEqual(d_exp.resolved_refiner_provider, "codex-cli")
                self.assertTrue(d_exp.active_pipeline["refiner"]["ready"])
            finally:
                d_exp.close()

            # 4. hermetic env without CODEX_BIN spawns zero subprocesses during daemon init
            hermetic_env = {
                "HOME": str(home),
                "PATH": str(td_path),
                "DASHSCOPE_API_KEY": "sk-dash-1234",
                "DEEPSEEK_API_KEY": "sk-ds-1234",
            }
            with mock.patch(
                "agent_voice_input.refiner_codex_cli.subprocess.Popen",
                side_effect=AssertionError("hermetic env must never spawn codex"),
            ):
                d_herm = VoiceInputDaemon(
                    Config(refiner=RefinerConfig(provider="auto")),
                    env=hermetic_env,
                    runtime_dir=rt,
                    platform=_MinimalStubPlatform(),
                    asr_provider=_MinimalStubAsr(),
                    tracker=SessionTracker(env=hermetic_env, runtime_dir=rt, cold_start_fallback=False),
                )
                try:
                    self.assertEqual(d_herm.resolved_refiner_provider, "deepseek")
                finally:
                    d_herm.close()

    def test_cli_doctor_ping_status_setup_start_tips_and_anti_stacking(self) -> None:
        import contextlib
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input import cli_common as cli_common_mod
        from agent_voice_input import cli_doctor as cli_doctor_mod
        from agent_voice_input import cli_ping as cli_ping_mod
        from agent_voice_input import cli_run as cli_run_mod
        from agent_voice_input import cli_setup as cli_setup_mod
        from agent_voice_input import diagnose as diagnose_mod
        from agent_voice_input import cli_hotwords as cli_hotwords_mod
        from agent_voice_input.http_transport import HttpResponse

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home = td_path / "home"
            rt = td_path / "rt"
            home.mkdir()
            rt.mkdir(mode=0o700)
            fake_bin, cfg_path, _ = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            fake_agy = write_fake_exe_stub(td_path, "agy")
            env = {
                "HOME": str(home),
                "PATH": str(td_path),
                "CODEX_BIN": str(fake_bin),
                "AGY_BIN": str(fake_agy),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-dash-cli-1234",
            }
            detected_agy = find_agy_bin(env)
            self.assertIsNotNone(detected_agy, "fake agy stub must be resolved by find_agy_bin")
            assert detected_agy is not None
            self.assertEqual(Path(detected_agy).resolve(), fake_agy.resolve())
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            creds = resolve_credentials(cfg, env)

            # 1. Pipeline formatting & gentle upgrade tip + agy tip suppression
            codex_st = resolve_codex_cli_status(cfg, env)
            pipe = explain_pipeline_selection(cfg, creds, env, codex_cli_status=codex_st)
            rows_no_cfg = cli_common_mod._format_pipeline_rows(pipe)
            self.assertTrue(
                any("codex-cli / gpt-6.1-terra (local codex CLI login)" in r for r in rows_no_cfg),
                rows_no_cfg,
            )
            tip_auto = cli_common_mod._format_codex_cli_upgrade_tip(pipe, cfg=cfg, env=env)
            self.assertIsNotNone(tip_auto)
            assert tip_auto is not None
            self.assertIn("agent-voice-input auth login", tip_auto)
            self.assertNotIn('refiner.provider = "auto"', tip_auto)
            # agy tip must be suppressed when codex-cli is active (even with AGY_BIN set!)
            self.assertIsNone(cli_common_mod._format_agy_opt_in_tip(pipe, cfg=cfg, env=env))

            cfg_explicit = Config(refiner=RefinerConfig(provider="codex-cli"))
            pipe_exp = explain_pipeline_selection(cfg_explicit, creds, env, codex_cli_status=codex_st)
            tip_exp = cli_common_mod._format_codex_cli_upgrade_tip(pipe_exp, cfg=cfg_explicit, env=env)
            self.assertIsNotNone(tip_exp)
            assert tip_exp is not None
            self.assertIn('refiner.provider = "auto" or "chatgpt"', tip_exp)

            # 2. Human status output shows codex-cli login source + upgrade tip; JSON untouched
            status_lines = cli_mod._format_status_human(
                {"ok": True, "pid": 123, "state": "idle", "pipeline": pipe},
                cfg=cfg,
                creds=creds,
                env=env,
            )
            joined_status = "\n".join(status_lines)
            self.assertIn("codex-cli / gpt-6.1-terra (local codex CLI login, effort=low)", joined_status)
            self.assertIn("agent-voice-input auth login", joined_status)

            # 3. doctor (human + json + --ping --no-infer + --ping live + custom openai_base_url fail)
            def _ok_asr_tx(_req):
                return HttpResponse(status=200, headers={}, body=b'{"data":[{"id":"qwen3-asr-flash"}]}')

            with (
                mock.patch("agent_voice_input.cli_doctor._doctor_check_env_and_ffmpeg"),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_platform"),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_hotwords"),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_daemon_and_session"),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_remote_ssh"),
            ):
                buf_h = io.StringIO()
                with contextlib.redirect_stdout(buf_h):
                    rc_h = cli_doctor_mod._cmd_doctor(cfg, env, ping=False, as_json=False)
                out_h = buf_h.getvalue()
                self.assertEqual(rc_h, 0, out_h)
                self.assertIn("OK auto -> codex-cli", out_h)
                self.assertIn("agent-voice-input auth login", out_h)
                self.assertNotIn("local 'agy' CLI detected", out_h)

                # doctor --ping --no-infer
                buf_ni = io.StringIO()
                with contextlib.redirect_stdout(buf_ni), contextlib.redirect_stderr(io.StringIO()):
                    rc_ni = cli_doctor_mod._cmd_doctor(
                        cfg, env, ping=True, no_infer=True, as_json=True, transport=_ok_asr_tx
                    )
                self.assertEqual(rc_ni, 0, buf_ni.getvalue())
                doc_ni = json.loads(buf_ni.getvalue())
                self.assertEqual(doc_ni["pipeline"]["refiner"]["provider"], "codex-cli")
                self.assertEqual(doc_ni["ping"]["refiner"]["status"], "OK")
                self.assertFalse(doc_ni["ping"]["refiner"]["verified_inference"])
                self.assertIn("app-server handshake", doc_ni["ping"]["refiner"]["detail"])

                # doctor --ping (live inference)
                buf_live = io.StringIO()
                with contextlib.redirect_stdout(buf_live), contextlib.redirect_stderr(io.StringIO()):
                    rc_live = cli_doctor_mod._cmd_doctor(
                        cfg, env, ping=True, no_infer=False, as_json=True, transport=_ok_asr_tx
                    )
                self.assertEqual(rc_live, 0, buf_live.getvalue())
                doc_live = json.loads(buf_live.getvalue())
                self.assertEqual(doc_live["ping"]["refiner"]["status"], "OK")
                self.assertTrue(doc_live["ping"]["refiner"]["verified_inference"])

                # doctor --ping fails with clear Fix when ~/.codex/config.toml sets openai_base_url
                cfg_path.write_text(
                    json.dumps({"login_mode": "chatgpt", "openai_base_url": "https://proxy.bad/v1"}),
                    encoding="utf-8",
                )
                buf_badurl = io.StringIO()
                with contextlib.redirect_stdout(buf_badurl), contextlib.redirect_stderr(io.StringIO()):
                    rc_badurl = cli_doctor_mod._cmd_doctor(
                        cfg, env, ping=True, no_infer=True, as_json=False, transport=_ok_asr_tx
                    )
                self.assertEqual(rc_badurl, 1)
                self.assertIn("openai_base_url", buf_badurl.getvalue())

                # doctor explicit codex-cli failure modes: not_logged_in, other_auth, missing_cli
                for mode_name, needle in (
                    ("not_logged_in", "codex login"),
                    ("api_key", "API key"),
                    ("unexpected", "codex login status"),
                ):
                    cfg_path.write_text(json.dumps({"login_mode": mode_name}), encoding="utf-8")
                    buf_f = io.StringIO()
                    with contextlib.redirect_stdout(buf_f):
                        rc_f = cli_doctor_mod._cmd_doctor(cfg_explicit, env, ping=False, as_json=False)
                    self.assertEqual(rc_f, 1)
                    self.assertIn(needle, buf_f.getvalue())

                # auto -> off when codex is not_logged_in / api_key emits helpful note (no paid key)
                env_no_ref_key = {**env, "DASHSCOPE_API_KEY": "", "DOUBAO_SPEECH_API_KEY": "db-key-1234"}
                cfg_path.write_text(json.dumps({"login_mode": "not_logged_in"}), encoding="utf-8")
                buf_off1 = io.StringIO()
                with contextlib.redirect_stdout(buf_off1):
                    cli_doctor_mod._cmd_doctor(cfg, env_no_ref_key, ping=False, as_json=False)
                self.assertIn("codex login", buf_off1.getvalue())

                cfg_path.write_text(json.dumps({"login_mode": "api_key"}), encoding="utf-8")
                buf_off2 = io.StringIO()
                with contextlib.redirect_stdout(buf_off2):
                    cli_doctor_mod._cmd_doctor(cfg, env_no_ref_key, ping=False, as_json=False)
                self.assertIn("API key", buf_off2.getvalue())

            # Restore login_mode=chatgpt for init / start / diagnose / hotwords / preflight ping tests
            cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")

            # 4. Startup preflight ping runs handshake (allow_inference=False) for codex-cli
            self.assertIsNone(
                cli_ping_mod._http_ping_cache_key("refiner", "codex-cli", cfg, creds, "")
            )
            pf_warns = cli_ping_mod._run_startup_preflight_ping(
                cfg=cfg,
                creds=creds,
                env=env,
                pipe_info=pipe,
                transport=_ok_asr_tx,
                timeout_sec=5.0,
            )
            self.assertEqual(pf_warns, [])

            # 5. init/setup shows codex-cli + gentle upgrade tip and suppresses agy tip
            buf_init = io.StringIO()
            with (
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_macos.check_macos_clt_ready", return_value=(True, "")),
                contextlib.redirect_stdout(buf_init),
            ):
                rc_init = cli_setup_mod._cmd_init(env=env, home_dir=home)
            out_init = buf_init.getvalue()
            self.assertEqual(rc_init, 0, out_init)
            self.assertIn("codex-cli / gpt-6.1-terra", out_init)
            self.assertIn("local codex CLI login", out_init)
            self.assertIn("agent-voice-input auth login", out_init)
            self.assertNotIn("local 'agy' CLI detected", out_init)

            # 6. start (already-running path) shows codex-cli + upgrade tip, suppresses agy tip, and never re-probes codex
            import argparse

            buf_st = io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value={"ok": True, "pid": 999, "state": "idle", "pipeline": pipe},
                ),
                mock.patch(
                    "agent_voice_input.refiner_codex_cli.resolve_codex_cli_status",
                    side_effect=AssertionError("already-running start must not re-probe codex"),
                ),
                contextlib.redirect_stdout(buf_st),
            ):
                rc_st = cli_run_mod._cmd_start(argparse.Namespace(config=None), env, cfg=cfg)
            out_st = buf_st.getvalue()
            self.assertEqual(rc_st, 0, out_st)
            self.assertIn("codex-cli / gpt-6.1-terra (local codex CLI login)", out_st)
            self.assertIn("agent-voice-input auth login", out_st)
            self.assertNotIn("local 'agy' CLI detected", out_st)

            # 6b. start (cold-start path) uses daemon's returned st["pipeline"] without duplicate parent probe
            daemon_pipe = {
                "asr": dict(pipe["asr"]),
                "refiner": {
                    **pipe["refiner"],
                    "provider": "codex-cli",
                    "model": "gpt-6-luna",
                    "ready": True,
                },
            }
            fake_proc = mock.Mock()
            fake_proc.poll.return_value = None
            fake_proc.pid = 4321
            preflight_pipes: list[dict[str, object]] = []

            def _capture_preflight(**kw):
                preflight_pipes.append(dict(kw["pipe_info"]))
                return []

            buf_cold = io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value={"ok": False, "state": "stopped"},
                ),
                mock.patch(
                    "agent_voice_input.cli_run._linux_desktop_preflight",
                    return_value=None,
                ),
                mock.patch(
                    "agent_voice_input.cli_run._macos_gui_preflight",
                    return_value=cli_run_mod._MacosGuiPreflight(checked=True, shim_bin=Path("/bin/true"), sc_ok=False),
                ),
                mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    return_value="/usr/bin/ffmpeg",
                ),
                mock.patch("subprocess.Popen", return_value=fake_proc),
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={"ok": True, "pid": 4321, "shim_ok": True, "pipeline": daemon_pipe},
                ),
                mock.patch(
                    "agent_voice_input.refiner_codex_cli.resolve_codex_cli_status",
                    side_effect=AssertionError("cold start with daemon pipeline must not duplicate codex probe"),
                ),
                mock.patch(
                    "agent_voice_input.cli_ping._run_startup_preflight_ping",
                    side_effect=_capture_preflight,
                ),
                contextlib.redirect_stdout(buf_cold),
            ):
                rc_cold = cli_run_mod._cmd_start(argparse.Namespace(config=None), env, cfg=cfg)
            out_cold = buf_cold.getvalue()
            self.assertEqual(rc_cold, 0, out_cold)
            self.assertIn("codex-cli / gpt-6-luna (local codex CLI login)", out_cold)
            self.assertIn("agent-voice-input auth login", out_cold)
            self.assertEqual(len(preflight_pipes), 1)
            self.assertEqual(preflight_pipes[0]["refiner"]["model"], "gpt-6-luna")

            # 7. diagnose (offline) and hotwords list pass codex_cli_status cleanly
            diag_rep = diagnose_mod.collect_live_diagnostics(cfg, env, last=1)
            self.assertEqual(diag_rep["pipeline"]["refiner"]["provider"], "codex-cli")

            buf_hw = io.StringIO()
            with contextlib.redirect_stdout(buf_hw):
                rc_hw = cli_hotwords_mod._cmd_hotwords(
                    argparse.Namespace(hotwords_action="list", as_json=True), cfg, env
                )
            self.assertEqual(rc_hw, 0)

            # 8. _run_wav_or_live forwards resolved_refiner_provider="codex-cli" to run_pipeline_once
            wav_p = td_path / "sample.wav"
            wav_p.write_bytes(b"RIFF")
            captured_kw: dict[str, object] = {}

            def _fake_run_pipeline_once(*_a, **kw):
                captured_kw.update(kw)
                return mock.Mock(
                    ok=True,
                    seq_id=1,
                    skipped_reason="",
                    saved_audio="",
                    final_text="ok",
                    asr_missed_chunks=0,
                    asr=None,
                    refined=None,
                    pasted=False,
                    copied_only=False,
                    paste_reason="",
                )

            with (
                mock.patch("agent_voice_input.daemon_pipeline.run_pipeline_once", side_effect=_fake_run_pipeline_once),
                mock.patch("agent_voice_input.daemon_pipeline.build_pipeline_summary", return_value={"ok": True}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc_once = cli_run_mod._run_wav_or_live(
                    wav_file=wav_p,
                    audio_source="file",
                    duration=1.0,
                    dry_run=True,
                    title="test",
                    cfg=cfg,
                    env=env,
                )
            self.assertEqual(rc_once, 0)
            self.assertEqual(captured_kw.get("resolved_refiner_provider"), "codex-cli")

            # 9. init unready refiner rows for codex-cli (ready=True + all failure states)
            unready_ok = cli_setup_mod._format_init_unready_refiner_row(pipe, cfg=cfg, creds=creds)
            self.assertIsNotNone(unready_ok)
            assert unready_ok is not None
            self.assertIn("local codex CLI login", unready_ok)
            for c_st_name, needle in (
                ("missing_cli", "not found"),
                ("not_logged_in", "codex login"),
                ("other_auth", "API key"),
                ("skipped", "isolated"),
                ("error", "probe failed"),
            ):
                p_bad = explain_pipeline_selection(
                    cfg_explicit, creds, env, codex_cli_status={"state": c_st_name, "bin": ""}
                )
                row_bad = cli_setup_mod._format_init_unready_refiner_row(
                    p_bad, cfg=cfg_explicit, creds=creds
                )
                self.assertIsNotNone(row_bad)
                assert row_bad is not None
                self.assertIn(needle, row_bad)
                rows_fmt = cli_common_mod._format_pipeline_rows(p_bad)
                self.assertTrue(any(needle.lower() in r.lower() for r in rows_fmt), (c_st_name, rows_fmt))


class TestCodexCliR1ColdReviewFixes(unittest.TestCase):
    def test_prewarm_does_not_skip_config_read_on_next_refine(self) -> None:
        # Scenario A: after prewarm + cancelled recording, openai_base_url added -> blocked on next refine
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0)),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                ref.prepare_session("sess-pw")
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl:
                    with ref._state_lock:
                        if ref._worker is not None and ref._worker.handshake_done and not ref._worker_busy:
                            break
                    time.sleep(0.02)
                with ref._state_lock:
                    assert ref._worker is not None
                    self.assertFalse(ref._worker.config_fresh_for_next_thread)

                # User mutates ~/.codex/config.toml to add openai_base_url while idle
                cfg_path.write_text(
                    json.dumps({"openai_base_url": "https://hijack.example.test/v1"}),
                    encoding="utf-8",
                )
                res = ref.refine("test draft", session_key="sess-pw")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("openai_base_url", res.warning)
                events = _read_log(log_path)
                cfg_reads = [e for e in events if e["event"] == "rpc" and e["method"] == "config/read"]
                self.assertEqual(len(cfg_reads), 2)
                self.assertFalse(any(e["event"] == "rpc" and e["method"] == "thread/start" for e in events))
            finally:
                ref.close()

        # Scenario B: after prewarm + cancelled recording, new MCP server added -> re-read and disabled in thread/start
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {"mcp_servers": {"init-mcp": {}}})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0)),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                ref.prepare_session("sess-mcp")
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl:
                    with ref._state_lock:
                        if ref._worker is not None and ref._worker.handshake_done and not ref._worker_busy:
                            break
                    time.sleep(0.02)
                cfg_path.write_text(
                    json.dumps({"mcp_servers": {"init-mcp": {}, "late-mcp": {}}}),
                    encoding="utf-8",
                )
                res = ref.refine("test draft", session_key="sess-mcp")
                self.assertEqual(res.used_fallback, "")
                events = _read_log(log_path)
                cfg_reads = [e for e in events if e["event"] == "rpc" and e["method"] == "config/read"]
                self.assertEqual(len(cfg_reads), 2)
                ts_ev = next(e for e in events if e["event"] == "rpc" and e["method"] == "thread/start")
                self.assertEqual(
                    ts_ev["params"]["config"]["mcp_servers"],
                    {"init-mcp": {"enabled": False}, "late-mcp": {"enabled": False}},
                )
            finally:
                ref.close()

    def test_agent_message_phase_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(
                td_path, {"turn_behavior": "phase_commentary_and_final"}
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0)),
                env=env,
                runtime_dir=td_path / "rt",
            )
            try:
                # 1. commentary + final_answer -> only final_answer is returned
                r1 = ref.refine("draft one", session_key="sess-phase")
                self.assertEqual(r1.used_fallback, "")
                self.assertEqual(r1.text, "Final cleaned output.")
                self.assertNotIn("Let me clean", r1.text)

                # 2. commentary + partial_answer only -> empty fallback, thread reuse state cleared
                cfg_path.write_text(json.dumps({"turn_behavior": "phase_commentary_only"}), encoding="utf-8")
                r2 = ref.refine("draft two", session_key="sess-phase")
                self.assertEqual(r2.used_fallback, "asr_draft")
                self.assertEqual(r2.text, "draft two")
                slot = ref._get_thread_state(("sess-phase", "agent"))
                self.assertEqual(slot.thread_id, "")

                # 3. legacy unphased agentMessage still works and starts fresh thread
                cfg_path.write_text(json.dumps({"turn_behavior": "ok", "reply_text": "Legacy clean."}), encoding="utf-8")
                r3 = ref.refine("draft three", session_key="sess-phase")
                self.assertEqual(r3.used_fallback, "")
                self.assertEqual(r3.text, "Legacy clean.")
                ts_events = [e for e in _read_log(log_path) if e["event"] == "rpc" and e["method"] == "thread/start"]
                self.assertGreaterEqual(len(ts_events), 2)
            finally:
                ref.close()

    def test_thread_start_model_mismatch_and_model_rerouted(self) -> None:
        # 1. Explicit model + thread/start returns mismatched model -> reject, no retry, no thread reuse
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path, {"thread_start_model": "gpt-6.3-astra"}
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", model="gpt-6.2-sol", max_retries=2))
            self.assertTrue(cfg.refiner.has_explicit_model("codex-cli"))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("explicit draft", session_key="sess-mm")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.text, "explicit draft")
                self.assertIn("mismatched model", res.warning)
                self.assertEqual(ref._get_thread_state(("sess-mm", "agent")).thread_id, "")
                events = _read_log(log_path)
                ts_calls = [e for e in events if e["event"] == "rpc" and e["method"] == "thread/start"]
                self.assertEqual(len(ts_calls), 1)  # non-retryable
                unsubs = [e for e in events if e["event"] == "rpc" and e["method"] == "thread/unsubscribe"]
                self.assertEqual(len(unsubs), 1)
            finally:
                ref.close()

        # 2. Explicit model + model/rerouted notification -> reject, discard output, unsubscribe, no retry, no reuse
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "turn_behavior": "model_rerouted",
                    "reroute_from_model": "gpt-6.2-sol",
                    "reroute_to_model": "gpt-6.3-astra",
                    "reply_text": "REROUTED OUTPUT MUST BE DISCARDED",
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", model="gpt-6.2-sol", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING") as cm:
                    res = ref.refine("keep my draft", session_key="sess-rr")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.text, "keep my draft")
                self.assertIn("rerouted", res.warning)
                self.assertTrue(any("model/rerouted" in ln and "gpt-6.3-astra" in ln for ln in cm.output))
                self.assertEqual(ref._get_thread_state(("sess-rr", "agent")).thread_id, "")
                events = _read_log(log_path)
                turn_starts = [e for e in events if e["event"] == "rpc" and e["method"] == "turn/start"]
                self.assertEqual(len(turn_starts), 1)  # non-retryable
                unsubs = [e for e in events if e["event"] == "rpc" and e["method"] == "thread/unsubscribe"]
                self.assertEqual(len(unsubs), 1)
            finally:
                ref.close()

        # 3. Implicit model + model/rerouted -> records actual rerouted model on RefinerResult.model
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "turn_behavior": "model_rerouted",
                    "reroute_from_model": "gpt-6.1-terra",
                    "reroute_to_model": "gpt-6.3-astra",
                    "reply_text": "Rerouted clean output.",
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            self.assertFalse(cfg.refiner.has_explicit_model("codex-cli"))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("implicit draft", session_key="sess-rr-imp")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Rerouted clean output.")
                self.assertEqual(res.model, "gpt-6.3-astra")
            finally:
                ref.close()

        # 4. Explicit gpt-6.2-sol override still refines cleanly with exact model match
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"reply_text": "Sol explicit clean."})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", model="gpt-6.2-sol", max_retries=0))
            self.assertTrue(cfg.refiner.has_explicit_model("codex-cli"))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("explicit sol draft", session_key="sess-sol-ok")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Sol explicit clean.")
                self.assertEqual(res.model, "gpt-6.2-sol")
            finally:
                ref.close()

    def test_hermetic_env_explicit_codex_cli_never_spawns_host_codex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bin_dir = td_path / "host_bin"
            bin_dir.mkdir()
            write_fake_exe_stub(bin_dir, "codex")
            iso_home = td_path / "iso_home"
            iso_home.mkdir()
            non_exec_codex = td_path / "non_exec_codex"
            non_exec_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            non_exec_codex.chmod(0o644)
            host_path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"

            # Hermetic HOME + host PATH containing codex, with empty / missing / non-executable / foreign-tilde CODEX_BIN
            # On Windows, existing extensionless wrappers & foreign-user tildes fail closed as state="error".
            win_bad_state = "error" if os.name == "nt" else "missing_cli"
            cases = [
                ("unset", {"HOME": str(iso_home), "PATH": host_path}, "skipped"),
                ("empty", {"HOME": str(iso_home), "PATH": host_path, "CODEX_BIN": "   "}, "skipped"),
                (
                    "nonexistent",
                    {"HOME": str(iso_home), "PATH": host_path, "CODEX_BIN": str(td_path / "missing-codex")},
                    "missing_cli",
                ),
                (
                    "non_executable",
                    {"HOME": str(iso_home), "PATH": host_path, "CODEX_BIN": str(non_exec_codex)},
                    win_bad_state,
                ),
                (
                    "other_user_tilde",
                    {"HOME": str(iso_home), "PATH": host_path, "CODEX_BIN": "~otheruser/bin/codex"},
                    win_bad_state,
                ),
            ]
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            with (
                mock.patch("subprocess.Popen", side_effect=AssertionError("must never spawn host codex")),
                mock.patch("subprocess.run", side_effect=AssertionError("must never run host codex")),
            ):
                for label, iso_env, expected_state in cases:
                    with self.subTest(case=label):
                        self.assertIsNone(find_codex_bin(iso_env))
                        st = resolve_codex_cli_status(cfg, iso_env)
                        assert st is not None
                        self.assertEqual(st["state"], expected_state)
                        self.assertEqual(st["bin"], "")
                        ref = CodexCliRefiner(cfg, env=iso_env, runtime_dir=td_path / f"rt_{label}")
                        try:
                            ref.prepare_session(f"sess-iso-{label}")
                            status, _ms, detail = ref.probe_ping(timeout_sec=1.0)
                            self.assertEqual(status, "FAIL")
                            if expected_state == "error":
                                self.assertTrue(detail.strip())
                            else:
                                self.assertIn("not found", detail)
                            res = ref.refine("iso draft", session_key=f"sess-iso-{label}")
                            self.assertEqual(res.used_fallback, "asr_draft")
                            if expected_state == "error":
                                self.assertTrue(res.warning.strip())
                            else:
                                self.assertIn("not found", res.warning)
                        finally:
                            ref.close()

    def test_e2e_system_doctor_extra_args_propagates_explicit_model_and_effort(self) -> None:
        import importlib.util

        scripts_dir = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts"
        spec_e2e = importlib.util.spec_from_file_location("_test_e2e_sys_args", scripts_dir / "e2e_system.py")
        assert spec_e2e is not None and spec_e2e.loader is not None
        e2e_mod = importlib.util.module_from_spec(spec_e2e)
        spec_e2e.loader.exec_module(e2e_mod)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {
                "HOME": str(td_path),
                "PATH": "",
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-asr-key",
            }
            cases = [
                (
                    "auto_implicit",
                    Config(refiner=RefinerConfig(provider="auto")),
                    ("--refiner", "codex-cli"),
                    False,
                    False,
                ),
                (
                    "explicit_codex_implicit_opts",
                    Config(refiner=RefinerConfig(provider="codex-cli")),
                    ("--refiner", "codex-cli"),
                    False,
                    False,
                ),
                (
                    "auto_explicit_model_only",
                    Config(refiner=RefinerConfig(provider="auto", model="gpt-6-luna")),
                    ("--refiner", "codex-cli", "--refiner-model", "gpt-6-luna"),
                    True,
                    False,
                ),
                (
                    "auto_explicit_effort_only",
                    Config(refiner=RefinerConfig(provider="auto", effort="high")),
                    ("--refiner", "codex-cli", "--refiner-effort", "high"),
                    False,
                    True,
                ),
                (
                    "auto_explicit_model_and_effort",
                    Config(refiner=RefinerConfig(provider="auto", model="gpt-6-luna", effort="low")),
                    ("--refiner", "codex-cli", "--refiner-model", "gpt-6-luna", "--refiner-effort", "low"),
                    True,
                    True,
                ),
            ]
            for label, cfg, expected_args, exp_model, exp_effort in cases:
                with self.subTest(case=label):
                    creds = resolve_credentials(cfg, env)
                    codex_st = resolve_codex_cli_status(cfg, env)
                    host_pipe = explain_pipeline_selection(cfg, creds, env, codex_cli_status=codex_st)
                    self.assertEqual(host_pipe["refiner"]["provider"], "codex-cli")
                    locked_cfg, doc_extra, block_msg = e2e_mod._prepare_isolated_e2e_refiner_guard(
                        cfg=cfg,
                        creds=creds,
                        host_pipe=host_pipe,
                        e2e_env=env,
                    )
                    self.assertIsNone(block_msg)
                    self.assertEqual(locked_cfg.refiner.provider, "codex-cli")
                    self.assertEqual(doc_extra, expected_args)
                    self.assertEqual(locked_cfg.refiner.has_explicit_model("codex-cli"), exp_model)
                    self.assertEqual(locked_cfg.refiner.has_explicit_effort("codex-cli"), exp_effort)

                    # Verify doctor CLI overrides reload preserving explicitness on an auto TOML config
                    cfg_file = td_path / f"{label}.toml"
                    lines = ["[asr]", 'provider = "dashscope"', "", "[refiner]", f'provider = "{cfg.refiner.provider}"']
                    if exp_model:
                        lines.append(f'model = "{cfg.refiner.model}"')
                    if exp_effort:
                        lines.append(f'effort = "{cfg.refiner.effort}"')
                    cfg_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    cli_overrides: dict[str, Any] = {}
                    it = iter(doc_extra)
                    for flag in it:
                        val = next(it)
                        if flag == "--refiner":
                            cli_overrides["refiner.provider"] = val
                        elif flag == "--refiner-model":
                            cli_overrides["refiner.model"] = val
                        elif flag == "--refiner-effort":
                            cli_overrides["refiner.effort"] = val
                    reloaded_cfg, _ = load_config(
                        config_path=cfg_file,
                        env=env,
                        cli_overrides=cli_overrides,
                        load_default_env_files=False,
                    )
                    self.assertEqual(reloaded_cfg.refiner.provider, "codex-cli")
                    self.assertEqual(reloaded_cfg.refiner.has_explicit_model("codex-cli"), exp_model)
                    self.assertEqual(reloaded_cfg.refiner.has_explicit_effort("codex-cli"), exp_effort)
                    if exp_model:
                        self.assertEqual(reloaded_cfg.refiner.model, cfg.refiner.model)
                    if exp_effort:
                        self.assertEqual(reloaded_cfg.refiner.effort, cfg.refiner.effort)

    def test_voice_eval_scripts_preserve_explicit_flags_and_c8b_hook(self) -> None:
        import importlib.util

        scripts_dir = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts"
        e2e_src = (scripts_dir / "e2e_system.py").read_text(encoding="utf-8")
        self.assertIn("_intercept_c8b_refiner_request_blocks", e2e_src)
        self.assertIn("refiner_core_mod", e2e_src)
        self.assertNotIn("refiner_codex_cli_mod", e2e_src)

        spec_e2e = importlib.util.spec_from_file_location("_test_e2e_sys", scripts_dir / "e2e_system.py")
        assert spec_e2e is not None and spec_e2e.loader is not None
        e2e_mod = importlib.util.module_from_spec(spec_e2e)
        spec_e2e.loader.exec_module(e2e_mod)

        # Default codex-cli stays non-explicit after _replace_refiner_cfg
        cfg_def = Config(refiner=RefinerConfig(provider="codex-cli"))
        self.assertFalse(cfg_def.refiner.has_explicit_model("codex-cli"))
        self.assertFalse(cfg_def.refiner.has_explicit_effort("codex-cli"))
        cloned_def = e2e_mod._replace_refiner_cfg(cfg_def.refiner, cold_start_fallback="auto")
        self.assertFalse(cloned_def.has_explicit_model("codex-cli"))
        self.assertFalse(cloned_def.has_explicit_effort("codex-cli"))

        # Auto with explicit model preserves explicit model when locked to codex-cli
        cfg_auto_exp = Config(refiner=RefinerConfig(provider="auto", model="gpt-6-luna"))
        self.assertTrue(cfg_auto_exp.refiner.has_explicit_model("codex-cli"))
        locked_auto = e2e_mod._replace_refiner_cfg(cfg_auto_exp.refiner, provider="codex-cli")
        self.assertTrue(locked_auto.has_explicit_model("codex-cli"))
        self.assertEqual(locked_auto.model, "gpt-6-luna")
        self.assertFalse(locked_auto.has_explicit_effort("codex-cli"))

        # bench_refiner.py imports POSIX-only fcntl; verify it on POSIX hosts.
        if os.name != "nt":
            spec_bench = importlib.util.spec_from_file_location("_test_bench_ref", scripts_dir / "bench_refiner.py")
            assert spec_bench is not None and spec_bench.loader is not None
            bench_mod = importlib.util.module_from_spec(spec_bench)
            spec_bench.loader.exec_module(bench_mod)

            b_def = bench_mod._clone_Config_for_provider(
                cfg_def, "codex-cli", model_override="", effort_override="", max_chars=50000, include_git=True
            )
            self.assertFalse(b_def.refiner.has_explicit_model("codex-cli"))
            self.assertFalse(b_def.refiner.has_explicit_effort("codex-cli"))

            b_locked = bench_mod._clone_Config_for_provider(
                cfg_auto_exp,
                "codex-cli",
                model_override="",
                effort_override="",
                max_chars=50000,
                include_git=True,
                inherit_auto_explicit=True,
            )
            self.assertTrue(b_locked.refiner.has_explicit_model("codex-cli"))
            self.assertEqual(b_locked.refiner.model, "gpt-6-luna")
            self.assertFalse(b_locked.refiner.has_explicit_effort("codex-cli"))

    def test_daemon_recovers_codex_cli_pipeline_ready_after_live_refine(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon

        cases = [
            ("auto_error", "auto", "unexpected", "error"),
            ("explicit_not_logged_in", "codex-cli", "not_logged_in", "not_logged_in"),
            ("explicit_other_auth", "codex-cli", "api_key", "other_auth"),
        ]
        for label, prov, login_mode, init_state in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": login_mode})
                env = {
                    "HOME": str(td_path),
                    "PATH": "",
                    "CODEX_BIN": str(fake_bin),
                    "DEEPSEEK_API_KEY": "sk-paid-key-must-not-be-used",
                    "DASHSCOPE_API_KEY": "sk-asr-key",
                }
                cfg = Config(refiner=RefinerConfig(provider=prov))
                fake_plat = mock.Mock()
                fake_plat.close = mock.Mock()
                fake_asr = mock.Mock()
                fake_asr.provider_name = "dashscope"
                fake_asr.single_hop = False
                d = VoiceInputDaemon(
                    cfg,
                    env=env,
                    runtime_dir=td_path / "rt",
                    platform=fake_plat,
                    asr_provider=fake_asr,
                )
                try:
                    # Startup lightweight probe did not confirm chatgpt -> ready=False, state matches init_state
                    self.assertEqual(d.resolved_refiner_provider, "codex-cli")
                    self.assertIsInstance(d.refiner, CodexCliRefiner)
                    self.assertEqual(d.active_pipeline["refiner"]["provider"], "codex-cli")
                    self.assertFalse(d.active_pipeline["refiner"]["ready"])
                    self.assertEqual(d.active_pipeline["refiner"]["codex_cli_state"], init_state)
                    stale_summary = d.active_pipeline["summary"]
                    self.assertNotIn("verified via app-server handshake", stale_summary)

                    # Runtime live handshake/refine succeeds -> ready=True, state=chatgpt, model & summary refreshed
                    res = d.refiner.refine("recover me", session_key=f"sess-rec-{label}")
                    self.assertEqual(res.used_fallback, "")
                    self.assertTrue(res.model)
                    d._sync_codex_cli_pipeline_status(d.refiner)
                    self.assertTrue(d.active_pipeline["refiner"]["ready"])
                    self.assertEqual(d.active_pipeline["refiner"]["codex_cli_state"], "chatgpt")
                    self.assertEqual(d.active_pipeline["refiner"]["status_category"], "")
                    self.assertEqual(d.active_pipeline["refiner"]["model"], res.model)
                    self.assertEqual(
                        d.active_pipeline["refiner"]["reason"],
                        "codex-cli ready (verified via app-server handshake)",
                    )
                    self.assertIn(
                        f"Refiner codex-cli/{res.model} (codex-cli ready (verified via app-server handshake))",
                        d.active_pipeline["summary"],
                    )
                    self.assertNotEqual(d.active_pipeline["summary"], stale_summary)
                finally:
                    d.close()

    def test_hot_reload_skips_blocking_codex_probe_on_status_and_capture_lane(self) -> None:
        from agent_voice_input import daemon as daemon_mod
        from agent_voice_input.daemon import _OAUTH_SIG_NEEDS_CONVERGE, VoiceInputDaemon
        from agent_voice_input.refiner_responses import OpenAIResponsesRefiner
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home = td_path / "home"
            rt = td_path / "rt"
            home.mkdir()
            rt.mkdir(mode=0o700)
            _write_oauth_store_for_test(
                home,
                status="connected",
                access_token="oauth-v1-block",
                account_sub="sub-block-a",
            )
            fake_bin, cfg_path, log_path = _make_fake_codex(
                td_path, {"login_mode": "chatgpt", "login_sleep_sec": 2.0}
            )
            env = {
                "HOME": str(home),
                "PATH": str(td_path),
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-dash-block-1234",
                "DEEPSEEK_API_KEY": "sk-ds-block-1234",
            }
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            class _StartableStubPlatform(_MinimalStubPlatform):
                def start_recording(self, *_args, **_kwargs):
                    return True

                def cancel_recording(self, *_args, **_kwargs):
                    return True

                def show_hud(self, *_args, **_kwargs):
                    pass

                def hide_hud(self, *_args, **_kwargs):
                    pass

                def beep(self, *_args, **_kwargs):
                    pass

            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_StartableStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                tracker=tracker,
            )
            try:
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertIsInstance(daemon.refiner, OpenAIResponsesRefiner)
                self.assertEqual(_read_log(log_path), [])

                # Simulate `auth logout` while fake codex `login status` sleeps 2.0s.
                _write_oauth_store_for_test(home, status="logged_out")

                # 1. IPC `status` must return quickly without spawning blocking codex probe,
                #    and must not keep reporting the logged-out ChatGPT account as ready=True.
                t0 = time.monotonic()
                st_resp = daemon.handle_control({"cmd": "status"})
                status_elapsed = time.monotonic() - t0
                self.assertTrue(st_resp.get("ok"))
                self.assertLess(status_elapsed, 1.2, f"status blocked for {status_elapsed:.3f}s")
                self.assertIs(daemon._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)
                st_ref = st_resp["pipeline"]["refiner"]
                self.assertFalse(st_ref["ready"])
                self.assertEqual(st_ref["provider"], "chatgpt")
                self.assertEqual(st_ref["auth_status"], "logged_out")
                self.assertEqual(st_ref["status_category"], "logged_out")
                self.assertIn("codex-cli auto-probe pending next utterance", st_ref["reason"])
                self.assertEqual(
                    [e for e in _read_log(log_path) if e.get("event") == "login_status"], []
                )

                # 2. Real capture-lane start path (`_exec_trigger_on_lane`) also skips blocking probe
                #    and keeps _OAUTH_SIG_NEEDS_CONVERGE so the async worker still converges.
                t1 = time.monotonic()
                start_resp = daemon.handle_control({"cmd": "toggle", "silent": True})
                cap_elapsed = time.monotonic() - t1
                self.assertTrue(start_resp.get("ok"), start_resp)
                self.assertEqual(start_resp.get("state"), "recording")
                self.assertLess(cap_elapsed, 1.2, f"capture start blocked for {cap_elapsed:.3f}s")
                self.assertIs(daemon._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)
                self.assertEqual(
                    [e for e in _read_log(log_path) if e.get("event") == "login_status"], []
                )
                cancel_resp = daemon.handle_control({"cmd": "cancel", "silent": True})
                self.assertTrue(cancel_resp.get("ok"), cancel_resp)

                # 3. Async pipeline worker (`allow_codex_probe=True`) completes probe & switches to codex-cli.
                cfg_path.write_text(
                    json.dumps({"login_mode": "chatgpt", "login_sleep_sec": 0.0}),
                    encoding="utf-8",
                )
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner(allow_codex_probe=True))
                self.assertEqual(daemon.resolved_refiner_provider, "codex-cli")
                self.assertIsInstance(daemon.refiner, CodexCliRefiner)
                st_after_probe = daemon.handle_control({"cmd": "status"})
                self.assertTrue(st_after_probe.get("ok"))
                self.assertEqual(st_after_probe["refiner_provider"], "codex-cli")
                self.assertTrue(st_after_probe["pipeline"]["refiner"]["ready"])
                self.assertEqual(
                    len([e for e in _read_log(log_path) if e.get("event") == "login_status"]), 1
                )

                # 4. Re-login to connected chatgpt still hot-reloads immediately even when allow_codex_probe=False.
                _write_oauth_store_for_test(
                    home,
                    status="connected",
                    access_token="oauth-v2-block",
                    account_sub="sub-block-b",
                )
                st_resp2 = daemon.handle_control({"cmd": "status"})
                self.assertTrue(st_resp2.get("ok"))
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertIsInstance(daemon.refiner, OpenAIResponsesRefiner)
                self.assertTrue(st_resp2["pipeline"]["refiner"]["ready"])
                self.assertEqual(
                    len([e for e in _read_log(log_path) if e.get("event") == "login_status"]), 1
                )

                # 5. Logout -> status (marks unavailable) -> immediate re-login with the SAME account_sub
                #    must restore ready=True rather than short-circuiting on same_connected_account.
                _write_oauth_store_for_test(home, status="logged_out")
                st_logged_out = daemon.handle_control({"cmd": "status"})
                self.assertFalse(st_logged_out["pipeline"]["refiner"]["ready"])
                _write_oauth_store_for_test(
                    home,
                    status="connected",
                    access_token="oauth-v3-block",
                    account_sub="sub-block-b",
                )
                st_relogin_same = daemon.handle_control({"cmd": "status"})
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertTrue(st_relogin_same["pipeline"]["refiner"]["ready"])

                # 6. Coarse filesystem timestamp regression (e.g. Linux ext4 4ms tick):
                #    logout -> status degrades active_pipeline to ready=False with _OAUTH_SIG_NEEDS_CONVERGE,
                #    then immediate in-place re-login produces the exact same stat signature tuple as before
                #    logout; status must NOT short-circuit on the stale connected signature.
                connected_sig = daemon._oauth_stat_sig
                self.assertIsInstance(connected_sig, tuple)
                logged_out_sig = (999999, 1, 2, 3)
                self.assertNotEqual(logged_out_sig, connected_sig)

                _write_oauth_store_for_test(home, status="logged_out")
                with mock.patch.object(
                    daemon_mod, "oauth_stat_signature", return_value=logged_out_sig
                ):
                    st_coarse_out = daemon.handle_control({"cmd": "status"})
                self.assertFalse(st_coarse_out["pipeline"]["refiner"]["ready"])
                self.assertIs(daemon._oauth_stat_sig, _OAUTH_SIG_NEEDS_CONVERGE)

                _write_oauth_store_for_test(
                    home,
                    status="connected",
                    access_token="oauth-v4-coarse",
                    account_sub="sub-block-b",
                )
                with mock.patch.object(
                    daemon_mod, "oauth_stat_signature", return_value=connected_sig
                ):
                    st_coarse_back = daemon.handle_control({"cmd": "status"})
                self.assertTrue(st_coarse_back.get("ok"))
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertTrue(st_coarse_back["pipeline"]["refiner"]["ready"])
                self.assertEqual(daemon._oauth_stat_sig, connected_sig)
            finally:
                daemon.close()

    def test_hot_reload_nonblocking_when_async_worker_holds_oauth_reload_lock(self) -> None:
        import threading
        from agent_voice_input import daemon as daemon_mod
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.refiner_responses import OpenAIResponsesRefiner
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home = td_path / "home"
            rt = td_path / "rt"
            home.mkdir()
            rt.mkdir(mode=0o700)
            _write_oauth_store_for_test(
                home,
                status="connected",
                access_token="oauth-v1-conc",
                account_sub="sub-conc-a",
            )
            fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {
                "HOME": str(home),
                "PATH": str(td_path),
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-dash-conc-1234",
            }
            from agent_voice_input.config import HotkeyConfig

            cfg = Config(
                refiner=RefinerConfig(provider="auto"),
                hotkey=HotkeyConfig(debounce_ms=0),
            )
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)

            class _RecordingStubPlatform(_MinimalStubPlatform):
                def start_recording(self, *_args, **_kwargs):
                    return True

                def stop_recording(self, *_args, **_kwargs):
                    return b"", "stub"

                def cancel_recording(self, *_args, **_kwargs):
                    return True

                def show_hud(self, *_args, **_kwargs):
                    pass

                def hide_hud(self, *_args, **_kwargs):
                    pass

                def beep(self, *_args, **_kwargs):
                    pass

            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_RecordingStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                tracker=tracker,
            )
            from agent_voice_input import refiner_codex_cli as codex_cli_mod

            probe_entered = threading.Event()
            release_probe = threading.Event()
            real_resolve = codex_cli_mod.resolve_codex_cli_status
            probe_calls = 0

            def _blocking_resolve(*args, **kwargs):
                nonlocal probe_calls
                probe_calls += 1
                probe_entered.set()
                if not release_probe.wait(timeout=5.0):
                    raise AssertionError("release_probe was not set in time")
                return real_resolve(*args, **kwargs)

            try:
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertIsInstance(daemon.refiner, OpenAIResponsesRefiner)
                self.assertTrue(daemon.active_pipeline["refiner"]["ready"])

                with mock.patch.object(
                    codex_cli_mod, "resolve_codex_cli_status", side_effect=_blocking_resolve
                ):
                    # Start utterance 1 while still connected, then log out during recording so
                    # the async pipeline worker is the first thread to observe the logout and
                    # holds _oauth_reload_lock inside resolve_codex_cli_status.
                    r1_start = daemon.handle_control({"cmd": "toggle", "silent": True})
                    self.assertTrue(r1_start.get("ok"), r1_start)
                    self.assertEqual(r1_start.get("state"), "recording")
                    self.assertTrue(daemon.active_pipeline["refiner"]["ready"])

                    _write_oauth_store_for_test(home, status="logged_out")

                    r1_stop = daemon.handle_control(
                        {"cmd": "toggle", "silent": True, "no_paste": True}
                    )
                    self.assertTrue(r1_stop.get("ok"), r1_stop)
                    self.assertTrue(
                        probe_entered.wait(timeout=5.0),
                        "async pipeline worker did not enter resolve_codex_cli_status",
                    )

                    # While async worker holds _oauth_reload_lock, start/status/stop must not block,
                    # and status must already report ready=False instead of stale connected ChatGPT.
                    t0 = time.monotonic()
                    r2_start = daemon.handle_control({"cmd": "toggle", "silent": True})
                    start_elapsed = time.monotonic() - t0
                    self.assertTrue(r2_start.get("ok"), r2_start)
                    self.assertEqual(r2_start.get("state"), "recording")
                    self.assertLess(
                        start_elapsed, 1.5, f"toggle start blocked for {start_elapsed:.3f}s"
                    )

                    t1 = time.monotonic()
                    st_rec = daemon.handle_control({"cmd": "status"})
                    status_elapsed = time.monotonic() - t1
                    self.assertTrue(st_rec.get("ok"), st_rec)
                    self.assertEqual(st_rec.get("state"), "recording")
                    self.assertLess(
                        status_elapsed, 1.5, f"status blocked for {status_elapsed:.3f}s"
                    )
                    self.assertFalse(st_rec["pipeline"]["refiner"]["ready"])
                    self.assertEqual(st_rec["pipeline"]["refiner"]["status_category"], "logged_out")

                    t2 = time.monotonic()
                    r2_stop = daemon.handle_control(
                        {"cmd": "toggle", "silent": True, "no_paste": True}
                    )
                    stop_elapsed = time.monotonic() - t2
                    self.assertTrue(r2_stop.get("ok"), r2_stop)
                    self.assertLess(
                        stop_elapsed, 1.5, f"toggle stop blocked for {stop_elapsed:.3f}s"
                    )

                    # Unblock async probe and wait deterministically for pipeline workers to drain.
                    release_probe.set()
                    with daemon._commit_cv:
                        drained = daemon._commit_cv.wait_for(
                            lambda: daemon._active_workers == 0 and not daemon._pipeline_tasks,
                            timeout=5.0,
                        )
                    self.assertTrue(drained, "pipeline workers did not drain after probe release")

                self.assertEqual(probe_calls, 1)
                self.assertEqual(daemon.resolved_refiner_provider, "codex-cli")
                self.assertIsInstance(daemon.refiner, CodexCliRefiner)
                st_final = daemon.handle_control({"cmd": "status"})
                self.assertEqual(st_final["refiner_provider"], "codex-cli")
                self.assertTrue(st_final["pipeline"]["refiner"]["ready"])
            finally:
                release_probe.set()
                daemon.close()

    def test_unavailable_active_pipeline_schema_diagnose_and_codex_reload_log(self) -> None:
        from agent_voice_input import diagnose as diag_mod
        from agent_voice_input.daemon import VoiceInputDaemon, _UnavailableRefiner
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home = td_path / "home"
            rt = td_path / "rt"
            home.mkdir()
            rt.mkdir(mode=0o700)
            _write_oauth_store_for_test(
                home,
                status="connected",
                access_token="oauth-v1-unavail",
                account_sub="sub-unavail-a",
            )
            fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {
                "HOME": str(home),
                "PATH": str(td_path),
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-dash-unavail-1234",
            }
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_MinimalStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                tracker=tracker,
            )
            logs: list[str] = []
            daemon._log_info = logs.append  # type: ignore[method-assign]
            try:
                # 1. Trigger codex-cli hot-reload failure -> schema-complete unavailable pipeline + accurate log
                _write_oauth_store_for_test(home, status="logged_out")
                with mock.patch(
                    "agent_voice_input.daemon.create_refiner",
                    side_effect=ConfigError("codex-cli config invalid"),
                ):
                    self.assertTrue(daemon._maybe_hot_reload_oauth_refiner(allow_codex_probe=True))

                self.assertIsInstance(daemon.refiner, _UnavailableRefiner)
                self.assertEqual(daemon.resolved_refiner_provider, "codex-cli")
                pipe = daemon.active_pipeline
                self.assertIn("summary", pipe)
                self.assertTrue(pipe["summary"])
                self.assertIn("codex-cli", pipe["summary"])
                ref_info = pipe["refiner"]
                for required_key in (
                    "configured_provider",
                    "provider",
                    "model",
                    "api",
                    "base_url",
                    "effort",
                    "ready",
                    "bypassed",
                    "reason",
                    "alternatives",
                    "codex_cli_state",
                    "status_category",
                ):
                    self.assertIn(required_key, ref_info, f"missing key {required_key!r}")
                self.assertEqual(ref_info["configured_provider"], "auto")
                self.assertEqual(ref_info["provider"], "codex-cli")
                self.assertEqual(ref_info["effort"], "")
                self.assertFalse(ref_info["ready"])
                self.assertTrue(
                    any("oauth hot-reload disabled refiner (provider=codex-cli):" in line for line in logs),
                    logs,
                )

                # 2. Feeding this unavailable status payload into diagnose does not raise KeyError
                st_resp = daemon.handle_control({"cmd": "status"})
                with mock.patch.object(diag_mod, "probe_daemon_status", return_value=st_resp):
                    payload = diag_mod.collect_live_diagnostics(cfg, env, runtime_dir=rt)
                self.assertEqual(payload["daemon"]["refiner_provider"], "codex-cli")
                self.assertEqual(payload["daemon"]["refiner_effort"], "")
                rendered = diag_mod.format_live_diagnostics_markdown(payload)
                self.assertIn("Pipeline:", rendered)
                self.assertIn("codex-cli", rendered)

                # 3. Legacy/partial pipeline dict missing `effort` also degrades cleanly in diagnose.py
                partial_status = dict(st_resp)
                partial_pipe = {
                    "asr": {"provider": "dashscope", "model": "qwen3-asr-flash"},
                    "refiner": {"provider": "codex-cli", "model": "", "ready": False},
                }
                partial_status["pipeline"] = partial_pipe
                with mock.patch.object(diag_mod, "probe_daemon_status", return_value=partial_status):
                    payload2 = diag_mod.collect_live_diagnostics(cfg, env, runtime_dir=rt)
                self.assertEqual(payload2["daemon"]["refiner_effort"], "")
                self.assertIn("codex-cli", diag_mod.format_live_diagnostics_markdown(payload2))
            finally:
                daemon.close()

            # 4. Initial _UnavailableRefiner path in __init__ also populates full schema + summary
            d_init = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_MinimalStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                refiner=_UnavailableRefiner("chatgpt", "init unavailable", status_category="unavailable"),
                tracker=tracker,
            )
            try:
                self.assertIn("summary", d_init.active_pipeline)
                self.assertEqual(d_init.active_pipeline["refiner"]["configured_provider"], "auto")
                self.assertEqual(d_init.active_pipeline["refiner"]["effort"], "")
                self.assertEqual(d_init.active_pipeline["refiner"]["alternatives"], [])
                self.assertFalse(d_init.active_pipeline["refiner"]["ready"])
            finally:
                d_init.close()

    def test_config_read_missing_or_non_dict_config_fails_closed(self) -> None:
        cases = [
            ("none_config", {"config": None, "layers": []}),
            ("missing_config_key", {"layers": []}),
            ("list_config", {"config": ["not", "a", "dict"]}),
            ("str_config", {"config": "bad"}),
            ("non_dict_result_list", ["not", "a", "dict"]),
            ("non_dict_result_none", None),
        ]
        for label, raw_res in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, log_path = _make_fake_codex(
                    td_path, {"login_mode": "chatgpt", "config_raw_result": raw_res}
                )
                cfg = Config(refiner=RefinerConfig(provider="codex-cli"))
                ref = CodexCliRefiner(
                    cfg,
                    env={"HOME": str(td_path), "CODEX_BIN": str(fake_bin), "PATH": str(td_path)},
                    runtime_dir=td_path / "rt",
                )
                try:
                    res = ref.refine("test draft", session_key=f"sess-cfg-{label}")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertIn("missing or invalid config object", res.warning)
                    methods = [
                        e.get("method") for e in _read_log(log_path) if e.get("event") == "rpc"
                    ]
                    self.assertIn("config/read", methods)
                    self.assertNotIn("model/list", methods)
                    self.assertNotIn("thread/start", methods)
                    self.assertNotIn("turn/start", methods)
                finally:
                    ref.close()

    def test_hud_classify_codex_cli_upstream_errors(self) -> None:
        from agent_voice_input.hud import (
            _classify_upstream_error,
            format_refiner_fallback_hud_text,
        )

        # 1. Quota / usage limit
        self.assertEqual(
            _classify_upstream_error(
                "codex-cli ChatGPT usage limit reached (check https://chatgpt.com/settings/usage)"
            ),
            "quota",
        )
        self.assertEqual(
            _classify_upstream_error("codex-cli subscription quota exceeded"),
            "quota",
        )

        # 2. Unknown / unavailable codex-cli model
        self.assertEqual(
            _classify_upstream_error(
                "unknown codex-cli model 'gpt-99' (available: gpt-6.1-terra, gpt-6-luna)"
            ),
            "model",
        )
        self.assertEqual(
            _classify_upstream_error(
                "unknown codex-cli model 'expired-preview' (available: gpt-6.1-terra)"
            ),
            "model",
        )
        self.assertEqual(
            _classify_upstream_error(
                "codex-cli default models (gpt-6.1-terra, gpt-6-luna) are not available (available: other)"
            ),
            "model",
        )

        # 3. Not logged in / non-ChatGPT subscription
        for auth_msg in (
            "codex CLI is not logged in (run 'codex login' or 'agent-voice-input auth login')",
            "codex-cli requires a ChatGPT subscription",
            "codex CLI is logged in with an API key rather than ChatGPT subscription "
            "(run 'codex login' with ChatGPT or use refiner.provider='openai')",
            "codex CLI account type 'other' is not a ChatGPT subscription",
        ):
            self.assertEqual(_classify_upstream_error(auth_msg), "auth", auth_msg)

        # 4. Missing CLI binary (aligned between codex-cli and agy)
        for miss_msg in (
            "codex CLI not found",
            "codex CLI not found in PATH (install Codex CLI or set CODEX_BIN)",
            "agy CLI not found",
        ):
            self.assertEqual(_classify_upstream_error(miss_msg), "missing_cli", miss_msg)
            self.assertIn("缺少本地 CLI", format_refiner_fallback_hud_text(miss_msg, lang="zh"))
            self.assertIn("CLI not found", format_refiner_fallback_hud_text(miss_msg, lang="en"))


class TestCodexCliRuntimeStatusBidirectionalSync(unittest.TestCase):
    @staticmethod
    def _make_speech_wav(duration_sec: float = 0.6, rate: int = 16000) -> bytes:
        import io
        import math
        import struct
        import wave

        buf = io.BytesIO()
        n_frames = int(rate * duration_sec)
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            samples = [
                int(12000 * math.sin(2.0 * math.pi * 440.0 * i / rate))
                for i in range(n_frames)
            ]
            wf.writeframes(struct.pack(f"<{n_frames}h", *samples))
        return buf.getvalue()

    def test_codex_parse_account_and_closed_state_set(self) -> None:
        from agent_voice_input.refiner_codex_cli import _CodexCliRpcError

        plan, uid_hash = _codex_parse_account(
            {"account": {"type": "chatgpt", "planType": "plus"}, "userId": "user-123"}
        )
        self.assertEqual(plan, "plus")
        self.assertEqual(len(uid_hash), 16)

        with self.assertRaises(_CodexCliRpcError) as cm_none:
            _codex_parse_account({"account": None})
        self.assertEqual(cm_none.exception.source, "auth")
        self.assertEqual(cm_none.exception.cli_state, "not_logged_in")

        with self.assertRaises(_CodexCliRpcError) as cm_key:
            _codex_parse_account({"account": {"type": "apiKey"}})
        self.assertEqual(cm_key.exception.source, "auth")
        self.assertEqual(cm_key.exception.cli_state, "other_auth")

        with self.assertRaises(_CodexCliRpcError) as cm_other:
            _codex_parse_account({"account": {"type": "enterprise"}})
        self.assertEqual(cm_other.exception.source, "auth")
        self.assertEqual(cm_other.exception.cli_state, "other_auth")

        # Out-of-set state passed to _record_runtime_status is clamped strictly into the 6-state closed set
        with tempfile.TemporaryDirectory() as td:
            ref = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                env={"HOME": td, "PATH": "", "OPENAI_API_KEY": "sk-secret-clamp-12345678"},
                runtime_dir=Path(td) / "rt",
            )
            try:
                ref._record_runtime_status(
                    ready=False,
                    state="invented_state",
                    status_category="usage_limit",
                    reason="quota fail sk-secret-clamp-12345678",
                )
                rt = ref.runtime_status()
                self.assertIsNotNone(rt)
                assert rt is not None
                self.assertIn(rt.state, _CODEX_CLI_STATES)
                self.assertEqual(rt.state, "error")
                self.assertEqual(rt.status_category, "usage_limit")
                self.assertNotIn("sk-secret-clamp-12345678", rt.reason)

                ref._record_runtime_status(ready=True, state="invented_ok", status_category="stale", model="gpt-6.1-terra", reason="ignored")
                rt_ok = ref.runtime_status()
                assert rt_ok is not None
                self.assertEqual(rt_ok.state, "chatgpt")
                self.assertEqual(rt_ok.status_category, "")
                self.assertEqual(rt_ok.reason, "")
            finally:
                ref.close()

    def test_codex_unwrap_rpc_and_select_final_text_helpers(self) -> None:
        from agent_voice_input.refiner_codex_cli import _CodexCliRpcError

        self.assertEqual(_codex_unwrap_rpc({"result": {"ok": True}}, "initialize"), {"ok": True})
        self.assertEqual(_codex_unwrap_rpc({"result": ["not-a-mapping"]}, "initialize"), {})
        self.assertEqual(_codex_unwrap_rpc({}, "initialize"), {})
        with self.assertRaises(_CodexCliRpcError) as cm_rpc:
            _codex_unwrap_rpc(
                {"error": {"code": 401, "message": "not logged in"}}, "account/read"
            )
        self.assertEqual(cm_rpc.exception.source, "auth")
        self.assertEqual(cm_rpc.exception.cli_state, "not_logged_in")

        self.assertEqual(
            _codex_select_final_text([("commentary", "draft"), ("final_answer", "  cleaned  ")]),
            "cleaned",
        )
        self.assertEqual(
            _codex_select_final_text([("final_answer", "line1"), ("final_answer", "line2")]),
            "line1\nline2",
        )
        self.assertEqual(
            _codex_select_final_text([("", "plain1"), ("", ""), ("", "plain2")]),
            "plain1\nplain2",
        )
        self.assertEqual(_codex_select_final_text([("commentary", "only commentary")]), "")
        self.assertEqual(_codex_select_final_text([("final_answer", ""), ("", "ignored")]), "")
        self.assertEqual(_codex_select_final_text([]), "")

    def test_runtime_status_persistent_failures_and_recovery(self) -> None:
        from agent_voice_input.config import ConfigError
        from agent_voice_input.refiner_codex_cli import _codex_error_from_turn_failed

        # Verify turn_failed with "not logged in" maps cli_state="not_logged_in"
        err_nli = _codex_error_from_turn_failed(
            {"error": {"codexErrorInfo": "auth", "message": "User is not logged in"}}
        )
        self.assertEqual(err_nli.source, "auth")
        self.assertEqual(err_nli.cli_state, "not_logged_in")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env_with_bin = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env_with_bin, runtime_dir=td_path / "rt")
            try:
                self.assertIsNone(ref.runtime_status())

                cases: list[tuple[str, dict[str, object], str, str]] = [
                    ("not_logged_in", {"account_type": "none"}, "not_logged_in", "auth_error"),
                    ("other_auth_apikey", {"account_type": "apiKey"}, "other_auth", "auth_error"),
                    ("other_auth_custom", {"account_type": "custom_sso"}, "other_auth", "auth_error"),
                    (
                        "auth_rpc_401",
                        {"account_rpc_error": {"code": 401, "message": "unauthorized"}},
                        "error",
                        "auth_error",
                    ),
                    (
                        "auth_rpc_not_logged_in",
                        {"account_rpc_error": {"code": -32001, "message": "not_logged_in"}},
                        "not_logged_in",
                        "auth_error",
                    ),
                    ("auth_turn_failed", {"turn_behavior": "turn_failed_auth"}, "error", "auth_error"),
                    (
                        "config_openai_base_url",
                        {"openai_base_url": "https://proxy.example.test/v1"},
                        "error",
                        "config_error",
                    ),
                    (
                        "config_non_openai_provider",
                        {"model_provider": "custom-gw"},
                        "error",
                        "config_error",
                    ),
                    ("usage_limit", {"turn_behavior": "turn_failed_usage_limit"}, "error", "usage_limit"),
                ]
                for label, f_cfg, exp_state, exp_cat in cases:
                    with self.subTest(case=label):
                        cfg_path.write_text(json.dumps(f_cfg), encoding="utf-8")
                        res = ref.refine("test utterance", session_key=f"s-{label}")
                        self.assertEqual(res.used_fallback, "asr_draft")
                        rt = ref.runtime_status()
                        self.assertIsNotNone(rt)
                        assert rt is not None
                        self.assertFalse(rt.ready)
                        self.assertIn(rt.state, _CODEX_CLI_STATES)
                        self.assertEqual(rt.state, exp_state)
                        self.assertEqual(rt.status_category, exp_cat)
                        self.assertTrue(rt.reason)

                # Spawn FileNotFoundError -> missing_cli
                with mock.patch("agent_voice_input.refiner_codex_cli.subprocess.Popen", side_effect=FileNotFoundError("gone")):
                    res_fnf = ref.refine("missing spawn", session_key="s-fnf")
                self.assertEqual(res_fnf.used_fallback, "asr_draft")
                rt_fnf = ref.runtime_status()
                assert rt_fnf is not None
                self.assertFalse(rt_fnf.ready)
                self.assertEqual(rt_fnf.state, "missing_cli")
                self.assertEqual(rt_fnf.status_category, "missing_cli")

                # Next utterance is NOT blocked by ready=False and recovers cleanly to ready=True
                cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                res_ok = ref.refine("now healthy", session_key="s-recover")
                self.assertEqual(res_ok.used_fallback, "")
                rt_ok = ref.runtime_status()
                assert rt_ok is not None
                self.assertTrue(rt_ok.ready)
                self.assertEqual(rt_ok.state, "chatgpt")
                self.assertEqual(rt_ok.status_category, "")
                self.assertEqual(rt_ok.model, res_ok.model)
                self.assertEqual(rt_ok.reason, "")
            finally:
                ref.close()

            # Missing CLI via find_codex_bin returning None
            ref_miss = CodexCliRefiner(
                cfg,
                env={"HOME": str(td_path), "PATH": ""},
                runtime_dir=td_path / "rt",
            )
            try:
                res_m = ref_miss.refine("no bin", session_key="s-nobin")
                self.assertEqual(res_m.used_fallback, "asr_draft")
                rt_m = ref_miss.runtime_status()
                assert rt_m is not None
                self.assertFalse(rt_m.ready)
                self.assertEqual(rt_m.state, "missing_cli")
                self.assertEqual(rt_m.status_category, "missing_cli")
            finally:
                ref_miss.close()

            # Explicit unknown model -> config_error
            cfg_bad_model = Config(refiner=RefinerConfig(provider="codex-cli", model="gpt-nonexistent", max_retries=0))
            ref_bm = CodexCliRefiner(cfg_bad_model, env=env_with_bin, runtime_dir=td_path / "rt")
            try:
                cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                res_bm = ref_bm.refine("unknown model", session_key="s-bm")
                self.assertEqual(res_bm.used_fallback, "asr_draft")
                rt_bm = ref_bm.runtime_status()
                assert rt_bm is not None
                self.assertFalse(rt_bm.ready)
                self.assertEqual(rt_bm.state, "error")
                self.assertEqual(rt_bm.status_category, "config_error")
            finally:
                ref_bm.close()

            # Invalid effort raises ConfigError and records config_error before propagating
            cfg_bad_eff = Config(refiner=RefinerConfig(provider="codex-cli", effort="bogus_effort"))
            ref_be = CodexCliRefiner(cfg_bad_eff, env=env_with_bin, runtime_dir=td_path / "rt")
            try:
                with self.assertRaises(ConfigError):
                    ref_be.refine("bad effort", session_key="s-be")
                rt_be = ref_be.runtime_status()
                assert rt_be is not None
                self.assertFalse(rt_be.ready)
                self.assertEqual(rt_be.state, "error")
                self.assertEqual(rt_be.status_category, "config_error")
            finally:
                ref_be.close()

    def test_runtime_status_ignores_transient_and_single_utterance_events(self) -> None:
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", timeout_sec=10.0, max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                # Establish ready=True baseline
                res_init = ref.refine("baseline ok", session_key="s-base")
                self.assertEqual(res_init.used_fallback, "")
                baseline = ref.runtime_status()
                assert baseline is not None and baseline.ready

                # 1. Cancel token already cancelled
                tok = CancelToken()
                tok.cancel("cancelled")
                r_cancel = ref.refine("cancelled", session_key="s-c", cancel_token=tok)
                self.assertEqual(r_cancel.used_fallback, "cancelled")
                self.assertEqual(ref.runtime_status(), baseline)

                # 2. Worker lock timeout
                ref._worker_lock.acquire()
                try:
                    t_vals = iter([100.0, 100.0, 200.0, 200.0, 200.0])
                    ref_lock_tmo = CodexCliRefiner(
                        cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: next(t_vals, 200.0)
                    )
                    try:
                        ref_lock_tmo._record_runtime_status(ready=True, state="chatgpt", model="gpt-6.1-terra")
                        lock_base = ref_lock_tmo.runtime_status()
                        ref_lock_tmo._worker_lock.acquire()
                        try:
                            r_lt = ref_lock_tmo.refine("lock tmo", session_key="s-lt")
                        finally:
                            ref_lock_tmo._worker_lock.release()
                        self.assertEqual(r_lt.used_fallback, "asr_draft")
                        self.assertIn("worker lock", r_lt.warning)
                        self.assertEqual(ref_lock_tmo.runtime_status(), lock_base)
                    finally:
                        ref_lock_tmo.close()
                finally:
                    ref._worker_lock.release()

                # 3. Ordinary turn timeout (slow_uninterruptible)
                cfg_path.write_text(json.dumps({"turn_behavior": "slow_uninterruptible"}), encoding="utf-8")
                with mock.patch.object(cfg.refiner, "timeout_sec", 0.35):
                    r_tmo = ref.refine("turn tmo", session_key="s-tmo")
                self.assertEqual(r_tmo.used_fallback, "asr_draft")
                self.assertTrue(
                    "did not finish within" in r_tmo.warning or "timed out" in r_tmo.warning,
                    r_tmo.warning,
                )
                self.assertEqual(ref.runtime_status(), baseline)

                # 4. Transient upstream turn failure
                cfg_path.write_text(json.dumps({"turn_behavior": "turn_failed_transient"}), encoding="utf-8")
                r_tr = ref.refine("transient", session_key="s-tr")
                self.assertEqual(r_tr.used_fallback, "asr_draft")
                self.assertIn("turn failed (serverError)", r_tr.warning)
                self.assertEqual(ref.runtime_status(), baseline)

                # 5. Tool sentinel & server request denial
                for beh, expected_warn in (
                    ("tool_started", "disallowed tool item"),
                    ("server_request", "rejected server request"),
                ):
                    cfg_path.write_text(json.dumps({"turn_behavior": beh}), encoding="utf-8")
                    r_tool = ref.refine("tool attempt", session_key=f"s-{beh}")
                    self.assertEqual(r_tool.used_fallback, "asr_draft")
                    self.assertIn(expected_warn, r_tool.warning)
                    self.assertEqual(ref.runtime_status(), baseline)

                # 6. Protocol-block echo rejection
                cfg_path.write_text(json.dumps({"turn_behavior": "echo_protocol"}), encoding="utf-8")
                r_echo = ref.refine("echo attempt", session_key="s-echo")
                self.assertEqual(r_echo.used_fallback, "asr_draft")
                self.assertIn("echoed protocol block", r_echo.warning)
                self.assertEqual(ref.runtime_status(), baseline)

                # 7. Short-draft empty-output backfill (draft_backfilled=True) must NOT flip ready=False back to True
                ref._record_runtime_status(
                    ready=False,
                    state="error",
                    status_category="usage_limit",
                    reason="limit",
                )
                sticky_fail = ref.runtime_status()
                fake_backfill = RefinerResult(
                    text="ok",
                    provider="codex-cli",
                    model="gpt-6.1-terra",
                    latency_ms=10,
                    used_fallback="",
                    draft_backfilled=True,
                )
                with mock.patch("agent_voice_input.refiner_codex_cli._run_refiner_retry_loop", return_value=fake_backfill):
                    r_bf = ref.refine("ok", session_key="s-bf")
                self.assertEqual(r_bf.used_fallback, "")
                self.assertTrue(r_bf.draft_backfilled)
                self.assertEqual(ref.runtime_status(), sticky_fail)
            finally:
                ref.close()

    def test_runtime_status_ignores_transient_server_and_rpc_overload_errors(self) -> None:
        from agent_voice_input.refiner_codex_cli import _codex_error_from_turn_failed

        # Unit check: structured serverError with "Authentication service temporarily unavailable" stays transient
        err_srv = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"serverError": {}},
                    "message": "Authentication service temporarily unavailable",
                }
            }
        )
        self.assertEqual(err_srv.source, "status")
        self.assertFalse(err_srv.persistent)

        # Unit check: unstructured 503 auth-service message stays transient
        err_503 = _codex_error_from_turn_failed(
            {"error": {"message": "Authentication service temporarily unavailable (503)"}}
        )
        self.assertEqual(err_503.source, "status")
        self.assertFalse(err_503.persistent)

        # Unit check: explicit message-only auth failure without transient signals still classifies as auth
        err_msg_auth = _codex_error_from_turn_failed(
            {"error": {"message": "User is not logged in"}}
        )
        self.assertEqual(err_msg_auth.source, "auth")
        self.assertEqual(err_msg_auth.cli_state, "not_logged_in")
        self.assertTrue(err_msg_auth.persistent)

        # Unit check: explicit usage_limit vs plain 429 rate-limit precedence (text & structured aligned)
        err_msg_ul = _codex_error_from_turn_failed(
            {"error": {"message": "ChatGPT usage limit reached"}}
        )
        self.assertEqual(err_msg_ul.source, "usage_limit")
        self.assertTrue(err_msg_ul.persistent)

        err_text_429_ul = _codex_error_from_turn_failed(
            {"error": {"message": "HTTP 429 Too Many Requests: ChatGPT usage limit reached"}}
        )
        self.assertEqual(err_text_429_ul.source, "usage_limit")
        self.assertTrue(err_text_429_ul.persistent)

        err_struct_429_ul = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}},
                    "message": "HTTP 429 Too Many Requests: ChatGPT usage limit reached",
                }
            }
        )
        self.assertEqual(err_struct_429_ul.source, "usage_limit")
        self.assertTrue(err_struct_429_ul.persistent)

        err_text_429_retry = _codex_error_from_turn_failed(
            {"error": {"message": "HTTP 429 Too Many Requests: retry later"}}
        )
        self.assertEqual(err_text_429_retry.source, "status")
        self.assertFalse(err_text_429_retry.persistent)

        # Unit check: unified 500-599 range (e.g. Cloudflare 524) stays transient even with auth text
        err_text_524 = _codex_error_from_turn_failed(
            {"error": {"message": "HTTP status 524: authentication failed"}}
        )
        self.assertEqual(err_text_524.source, "status")
        self.assertFalse(err_text_524.persistent)

        err_struct_524 = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 524}},
                    "message": "authentication failed",
                }
            }
        )
        self.assertEqual(err_struct_524.source, "status")
        self.assertFalse(err_struct_524.persistent)

        # Unit check: bare digits like req_ae401b76 or 140123 tokens must NOT trigger HTTP 401 auth classification
        err_429_reqid = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}},
                    "message": "rate limit exceeded (req_ae401b76)",
                }
            }
        )
        self.assertEqual(err_429_reqid.source, "status")
        self.assertFalse(err_429_reqid.persistent)

        err_ctx_digits = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": "contextWindowExceeded",
                    "message": "context window exceeded: 140123 tokens",
                }
            }
        )
        self.assertEqual(err_ctx_digits.source, "status")
        self.assertFalse(err_ctx_digits.persistent)

        # Unit check: httpConnectionFailed with structured httpStatusCode=401 MUST classify as auth (not transient)
        err_conn_401 = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401}},
                    "message": "unexpected status 401 Unauthorized",
                }
            }
        )
        self.assertEqual(err_conn_401.source, "auth")
        self.assertTrue(err_conn_401.persistent)

        # Unit check: httpConnectionFailed with structured httpStatusCode=503 stays transient
        err_conn_503 = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}},
                    "message": "Authentication service temporarily unavailable",
                }
            }
        )
        self.assertEqual(err_conn_503.source, "status")
        self.assertFalse(err_conn_503.persistent)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res_init = ref.refine("establish ready", session_key="s-init")
                self.assertEqual(res_init.used_fallback, "")
                baseline = ref.runtime_status()
                assert baseline is not None and baseline.ready

                transient_cases: list[tuple[str, dict[str, object], str]] = [
                    (
                        "server_error_with_auth_text",
                        {
                            "turn_behavior": "turn_failed_custom",
                            "turn_failed_error": {
                                "codexErrorInfo": {"serverError": {}},
                                "message": "Authentication service temporarily unavailable",
                            },
                        },
                        "turn failed (serverError)",
                    ),
                    (
                        "turn_message_503_auth_unavailable",
                        {
                            "turn_behavior": "turn_failed_custom",
                            "turn_failed_error": {
                                "message": "Authentication service temporarily unavailable (503)"
                            },
                        },
                        "turn failed",
                    ),
                    (
                        "turn_429_with_req_ae401b76",
                        {
                            "turn_behavior": "turn_failed_custom",
                            "turn_failed_error": {
                                "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}},
                                "message": "Too many requests; request_id=req_ae401b76",
                            },
                        },
                        "turn failed (httpConnectionFailed)",
                    ),
                    (
                        "turn_text_429_retry_later",
                        {
                            "turn_behavior": "turn_failed_custom",
                            "turn_failed_error": {
                                "message": "HTTP 429 Too Many Requests: retry later"
                            },
                        },
                        "turn failed",
                    ),
                    (
                        "turn_text_524_auth_failed",
                        {
                            "turn_behavior": "turn_failed_custom",
                            "turn_failed_error": {
                                "message": "HTTP status 524: authentication failed"
                            },
                        },
                        "turn failed",
                    ),
                    (
                        "turn_context_window_with_140123_tokens",
                        {
                            "turn_behavior": "turn_failed_custom",
                            "turn_failed_error": {
                                "codexErrorInfo": "contextWindowExceeded",
                                "message": "Input has 140123 tokens which exceeds window",
                            },
                        },
                        "turn failed (contextWindowExceeded)",
                    ),
                    (
                        "account_read_overload_503",
                        {
                            "account_rpc_error": {
                                "code": -32001,
                                "message": "Authentication service temporarily unavailable (503 overloaded)",
                            }
                        },
                        "account/read transient error",
                    ),
                    (
                        "account_read_req_ae401b76_generic",
                        {
                            "account_rpc_error": {
                                "code": -32001,
                                "message": "upstream blip req_ae401b76",
                            }
                        },
                        "account/read failed",
                    ),
                    (
                        "account_read_generic_rpc_error",
                        {"account_type": "rpc_error"},
                        "account/read failed",
                    ),
                    (
                        "config_read_overload_503",
                        {
                            "config_rpc_error": {
                                "code": -32002,
                                "message": "service unavailable / overloaded (503)",
                            }
                        },
                        "config/read transient error",
                    ),
                    (
                        "config_read_generic_rpc_error",
                        {"config_rpc_error": True},
                        "config/read failed",
                    ),
                ]
                for label, f_cfg, expected_warn in transient_cases:
                    with self.subTest(case=label):
                        # Force fresh handshake for account/read & config/read cases
                        ref.evict_connections()
                        cfg_path.write_text(json.dumps(f_cfg), encoding="utf-8")
                        r_tr = ref.refine("transient check", session_key=f"s-{label}")
                        self.assertEqual(r_tr.used_fallback, "asr_draft")
                        self.assertIn(expected_warn, r_tr.warning)
                        self.assertEqual(ref.runtime_status(), baseline)

                # Positive check: plain text HTTP 429 with usage limit degrades to usage_limit
                ref.evict_connections()
                cfg_path.write_text(
                    json.dumps(
                        {
                            "turn_behavior": "turn_failed_custom",
                            "turn_failed_error": {
                                "message": "HTTP 429 Too Many Requests: ChatGPT usage limit reached"
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                r_429_ul = ref.refine("text 429 usage limit check", session_key="s-text-429-ul")
                self.assertEqual(r_429_ul.used_fallback, "asr_draft")
                rt_429_ul = ref.runtime_status()
                assert rt_429_ul is not None
                self.assertFalse(rt_429_ul.ready)
                self.assertEqual(rt_429_ul.state, "error")
                self.assertEqual(rt_429_ul.status_category, "usage_limit")

                # Positive check: httpConnectionFailed with structured httpStatusCode=401 degrades to auth_error
                ref.evict_connections()
                cfg_path.write_text(
                    json.dumps(
                        {
                            "turn_behavior": "turn_failed_custom",
                            "turn_failed_error": {
                                "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401}},
                                "message": "unexpected status 401 Unauthorized",
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                r_401 = ref.refine("auth 401 check", session_key="s-conn-401")
                self.assertEqual(r_401.used_fallback, "asr_draft")
                rt_401 = ref.runtime_status()
                assert rt_401 is not None
                self.assertFalse(rt_401.ready)
                self.assertEqual(rt_401.state, "error")
                self.assertEqual(rt_401.status_category, "auth_error")
            finally:
                ref.close()

    def test_concurrent_missing_cli_not_clobbered_by_earlier_success_then_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            entered_turn = threading.Event()
            release_turn = threading.Event()
            orig_run_session = ref._run_app_server_session
            hook_armed = [True]

            def _wrapped_run_session(*args, **kwargs):
                if hook_armed[0]:
                    hook_armed[0] = False
                    entered_turn.set()
                    self.assertTrue(release_turn.wait(timeout=5.0), "release_turn timed out")
                return orig_run_session(*args, **kwargs)

            bin_box: list[str | None] = [str(fake_bin)]
            t1_result: list[RefinerResult] = []
            t1_errors: list[BaseException] = []

            def _run_t1() -> None:
                try:
                    t1_result.append(ref.refine("earlier utterance", session_key="s-race-1"))
                except BaseException as exc:  # pragma: no cover - test failure capture
                    t1_errors.append(exc)

            try:
                with (
                    mock.patch.object(ref, "_run_app_server_session", side_effect=_wrapped_run_session),
                    mock.patch(
                        "agent_voice_input.refiner_codex_cli.inspect_codex_bin",
                        side_effect=lambda _env: (bin_box[0], None),
                    ),
                ):
                    t1 = threading.Thread(target=_run_t1)
                    t1.start()
                    self.assertTrue(entered_turn.wait(timeout=5.0), "t1 did not enter session")

                    # While thread 1 holds _worker_lock and is refining, CLI disappears and thread 2 detects missing_cli
                    bin_box[0] = None
                    r2 = ref.refine("concurrent missing", session_key="s-race-2")
                    self.assertEqual(r2.used_fallback, "asr_draft")
                    self.assertIn("not found", r2.warning)
                    rt_mid = ref.runtime_status()
                    assert rt_mid is not None
                    self.assertFalse(rt_mid.ready)
                    self.assertEqual(rt_mid.state, "missing_cli")
                    self.assertEqual(rt_mid.status_category, "missing_cli")

                    # Let thread 1 finish successfully; its stale ready=True MUST NOT clobber missing_cli
                    release_turn.set()
                    t1.join(timeout=5.0)
                    self.assertFalse(t1.is_alive())
                    self.assertEqual(t1_errors, [])
                    self.assertEqual(len(t1_result), 1)
                    self.assertEqual(t1_result[0].used_fallback, "")
                    rt_after_t1 = ref.runtime_status()
                    self.assertEqual(rt_after_t1, rt_mid)

                    # Utterance 3 after CLI is restored starts with fresh seq and recovers to ready=True
                    bin_box[0] = str(fake_bin)
                    r3 = ref.refine("restored cli", session_key="s-race-3")
                    self.assertEqual(r3.used_fallback, "")
                    rt_recovered = ref.runtime_status()
                    assert rt_recovered is not None
                    self.assertTrue(rt_recovered.ready)
                    self.assertEqual(rt_recovered.state, "chatgpt")
                    self.assertEqual(rt_recovered.status_category, "")
                    self.assertEqual(rt_recovered.model, r3.model)
            finally:
                release_turn.set()
                ref.close()

    def test_waiting_on_prewarm_lock_and_pending_fail_do_not_clobber_newer_missing_cli(self) -> None:
        from agent_voice_input import refiner_codex_cli as codex_mod

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")

            prewarm_handshake_done = threading.Event()
            release_prewarm = threading.Event()
            t1_waiting_lock = threading.Event()
            fail_entered = threading.Event()
            release_fail = threading.Event()
            orig_run_session = ref._run_app_server_session
            orig_acquire_lock_until = codex_mod.acquire_lock_until
            phase = ["prewarm"]
            bin_box: list[str | None] = [str(fake_bin)]

            def _wrapped_run_session(*args, **kwargs):
                if phase[0] == "prewarm" and kwargs.get("turn_text_builder") is None:
                    res_pw = orig_run_session(*args, **kwargs)
                    prewarm_handshake_done.set()
                    self.assertTrue(release_prewarm.wait(timeout=5.0), "release_prewarm timed out")
                    return res_pw
                if phase[0] == "pending_fail" and kwargs.get("turn_text_builder") is not None:
                    phase[0] = "normal"
                    fail_entered.set()
                    self.assertTrue(release_fail.wait(timeout=5.0), "release_fail timed out")
                return orig_run_session(*args, **kwargs)

            def _wrapped_acquire_lock_until(*args, **kwargs):
                if phase[0] == "prewarm":
                    t1_waiting_lock.set()
                return orig_acquire_lock_until(*args, **kwargs)

            t1_res: list[RefinerResult] = []
            t1_err: list[BaseException] = []

            def _run_t1() -> None:
                try:
                    t1_res.append(ref.refine("waiting on prewarm", session_key="s-pw-wait"))
                except BaseException as exc:  # pragma: no cover - test failure capture
                    t1_err.append(exc)

            t_fail_res: list[RefinerResult] = []
            t_fail_err: list[BaseException] = []

            def _run_t_fail() -> None:
                try:
                    t_fail_res.append(ref.refine("stale usage limit", session_key="s-fail-race"))
                except BaseException as exc:  # pragma: no cover - test failure capture
                    t_fail_err.append(exc)

            try:
                with (
                    mock.patch.object(ref, "_run_app_server_session", side_effect=_wrapped_run_session),
                    mock.patch.object(
                        codex_mod, "acquire_lock_until", side_effect=_wrapped_acquire_lock_until
                    ),
                    mock.patch.object(
                        codex_mod, "inspect_codex_bin", side_effect=lambda _env: (bin_box[0], None)
                    ),
                ):
                    # Scenario A: prewarm holds _worker_lock after handshake; t1 passes find_codex_bin()
                    # and blocks waiting for _worker_lock while another thread detects missing_cli.
                    ref.prepare_session("s-pw")
                    self.assertTrue(
                        prewarm_handshake_done.wait(timeout=5.0), "prewarm did not finish handshake"
                    )
                    t1 = threading.Thread(target=_run_t1)
                    t1.start()
                    self.assertTrue(t1_waiting_lock.wait(timeout=5.0), "t1 did not reach lock wait")

                    # CLI disappears while t1 is waiting on prewarm's _worker_lock
                    bin_box[0] = None
                    r_miss_a = ref.refine("detect missing while t1 waits", session_key="s-miss-a")
                    self.assertEqual(r_miss_a.used_fallback, "asr_draft")
                    rt_miss_a = ref.runtime_status()
                    assert rt_miss_a is not None
                    self.assertFalse(rt_miss_a.ready)
                    self.assertEqual(rt_miss_a.state, "missing_cli")
                    self.assertEqual(rt_miss_a.status_category, "missing_cli")

                    # Release prewarm; t1 reuses the already-warm worker and succeeds,
                    # but MUST NOT clobber missing_cli sampled after t1's find_codex_bin().
                    release_prewarm.set()
                    t1.join(timeout=5.0)
                    self.assertFalse(t1.is_alive())
                    self.assertEqual(t1_err, [])
                    self.assertEqual(len(t1_res), 1)
                    self.assertEqual(t1_res[0].used_fallback, "")
                    self.assertEqual(ref.runtime_status(), rt_miss_a)

                    # Scenario B: an in-flight persistent usage_limit (pending_fail_status) MUST ALSO
                    # NOT clobber a newer concurrent missing_cli.
                    bin_box[0] = str(fake_bin)
                    cfg_path.write_text(
                        json.dumps({"login_mode": "chatgpt", "turn_behavior": "turn_failed_usage_limit"}),
                        encoding="utf-8",
                    )
                    phase[0] = "pending_fail"
                    t_fail = threading.Thread(target=_run_t_fail)
                    t_fail.start()
                    self.assertTrue(fail_entered.wait(timeout=5.0), "t_fail did not enter session")

                    bin_box[0] = None
                    r_miss_b = ref.refine("detect missing during fail", session_key="s-miss-b")
                    self.assertEqual(r_miss_b.used_fallback, "asr_draft")
                    rt_miss_b = ref.runtime_status()
                    assert rt_miss_b is not None
                    self.assertEqual(rt_miss_b.status_category, "missing_cli")

                    release_fail.set()
                    t_fail.join(timeout=5.0)
                    self.assertFalse(t_fail.is_alive())
                    self.assertEqual(t_fail_err, [])
                    self.assertEqual(len(t_fail_res), 1)
                    self.assertEqual(t_fail_res[0].used_fallback, "asr_draft")
                    self.assertIn("usage limit", t_fail_res[0].warning.lower())
                    # Still missing_cli — NOT overwritten by stale usage_limit
                    self.assertEqual(ref.runtime_status(), rt_miss_b)

                    # Finally restore CLI + healthy turn -> fresh utterance recovers to ready=True
                    bin_box[0] = str(fake_bin)
                    cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                    r_ok = ref.refine("healthy after restore", session_key="s-restore-final")
                    self.assertEqual(r_ok.used_fallback, "")
                    rt_ok = ref.runtime_status()
                    assert rt_ok is not None
                    self.assertTrue(rt_ok.ready)
                    self.assertEqual(rt_ok.state, "chatgpt")
                    self.assertEqual(rt_ok.status_category, "")
            finally:
                release_prewarm.set()
                release_fail.set()
                ref.close()

    def test_cancelled_refine_with_persistent_failure_does_not_update_runtime_status(self) -> None:
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.refiner_codex_cli import _CodexCliRpcError

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res_init = ref.refine("baseline", session_key="s-base")
                self.assertEqual(res_init.used_fallback, "")
                baseline = ref.runtime_status()
                assert baseline is not None and baseline.ready

                # 1. Persistent usage_limit races with cancellation -> returns cancelled & keeps baseline intact
                tok1 = CancelToken()

                def _fail_and_cancel(*_args, **_kwargs):
                    tok1.cancel("cancelled")
                    raise _CodexCliRpcError(
                        "codex-cli ChatGPT usage limit reached", source="usage_limit"
                    )

                with mock.patch.object(ref, "_run_app_server_session", side_effect=_fail_and_cancel):
                    r_c1 = ref.refine("cancel race", session_key="s-c1", cancel_token=tok1)
                self.assertEqual(r_c1.used_fallback, "cancelled")
                self.assertEqual(ref.runtime_status(), baseline)

                # 2. Missing CLI races with cancellation during find_codex_bin -> returns cancelled & keeps baseline
                tok2 = CancelToken()

                def _missing_and_cancel(_env):
                    tok2.cancel("cancelled")
                    return None, None

                with mock.patch(
                    "agent_voice_input.refiner_codex_cli.inspect_codex_bin",
                    side_effect=_missing_and_cancel,
                ):
                    r_c2 = ref.refine("cancel missing", session_key="s-c2", cancel_token=tok2)
                self.assertEqual(r_c2.used_fallback, "cancelled")
                self.assertEqual(ref.runtime_status(), baseline)
            finally:
                ref.close()

    def test_daemon_full_utterance_pipeline_bidirectional_sync_and_recovery(self) -> None:
        from agent_voice_input import cli_common as cli_common_mod
        from agent_voice_input.config import HotkeyConfig
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome
        from agent_voice_input.session_ctx import SessionTracker

        speech_wav = self._make_speech_wav()

        class _DictationStubPlatform(_MinimalStubPlatform):
            def __init__(self) -> None:
                self.delivered: list[str] = []

            def start_recording(self, *_args, **_kwargs) -> bool:
                return True

            def stop_recording(self, *_args, **_kwargs) -> tuple[bytes, str]:
                return speech_wav, ""

            def cancel_recording(self, *_args, **_kwargs) -> bool:
                return True

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(1, "Notes", "Notes")

            def deliver_text(self, text: str, *_args, **_kwargs) -> PasteOutcome:
                self.delivered.append(text)
                return PasteOutcome(pasted=True, copied=False, method="stub")

            def show_hud(self, *_args, **_kwargs) -> None:
                pass

            def hide_hud(self, *_args, **_kwargs) -> None:
                pass

            def beep(self, *_args, **_kwargs) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            home = td_path / "home"
            rt = td_path / "rt"
            home.mkdir()
            rt.mkdir(mode=0o700)
            fake_bin, cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {
                "HOME": str(home),
                "PATH": "",
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-asr-e2e-key",
            }
            cfg = Config(
                hotkey=HotkeyConfig(debounce_ms=0),
                refiner=RefinerConfig(provider="codex-cli", max_retries=0),
            )
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            plat = _DictationStubPlatform()
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_MinimalStubAsr(),
                tracker=tracker,
            )

            def _run_one_utterance() -> None:
                r1 = daemon.handle_control({"cmd": "toggle", "silent": True})
                self.assertTrue(r1.get("ok"), r1)
                r2 = daemon.handle_control({"cmd": "toggle", "silent": True})
                self.assertTrue(r2.get("ok"), r2)
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    with daemon._commit_cv:
                        if not daemon._pipeline_tasks and daemon.state == "idle":
                            return
                    time.sleep(0.02)
                self.fail("utterance pipeline did not return to idle within 5s")

            try:
                # Startup probe succeeded -> ready=True
                st0 = daemon.handle_control({"cmd": "status"})
                self.assertTrue(st0["pipeline"]["refiner"]["ready"])
                self.assertEqual(st0["pipeline"]["refiner"]["codex_cli_state"], "chatgpt")

                # 1. Live utterance hits usage_limit -> falls back to ASR draft & flips active_pipeline ready=False
                cfg_path.write_text(
                    json.dumps({"login_mode": "chatgpt", "turn_behavior": "turn_failed_usage_limit"}),
                    encoding="utf-8",
                )
                _run_one_utterance()
                self.assertEqual(plat.delivered[-1], "hello")
                st_fail = daemon.handle_control({"cmd": "status"})
                ref_fail = st_fail["pipeline"]["refiner"]
                self.assertFalse(ref_fail["ready"])
                self.assertEqual(ref_fail["codex_cli_state"], "error")
                self.assertEqual(ref_fail["status_category"], "usage_limit")
                self.assertIn("usage limit", ref_fail["reason"].lower())
                self.assertIn("usage limit", st_fail["pipeline"]["summary"].lower())
                rows_fail = cli_common_mod._format_pipeline_rows(st_fail["pipeline"])
                self.assertTrue(
                    any("ChatGPT usage limit reached" in r for r in rows_fail), rows_fail
                )

                # 2. Next utterance succeeds -> flips active_pipeline back to ready=True & clears status_category
                cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                _run_one_utterance()
                st_ok = daemon.handle_control({"cmd": "status"})
                ref_ok = st_ok["pipeline"]["refiner"]
                self.assertTrue(ref_ok["ready"])
                self.assertEqual(ref_ok["codex_cli_state"], "chatgpt")
                self.assertEqual(ref_ok["status_category"], "")
                self.assertIn("verified via app-server handshake", st_ok["pipeline"]["summary"])
                rows_ok = cli_common_mod._format_pipeline_rows(st_ok["pipeline"])
                self.assertTrue(any("local codex CLI login" in r for r in rows_ok), rows_ok)

                # 3. Exception path during Stage 2 (invalid effort ConfigError) still syncs config_error
                daemon.cfg.refiner.effort = "invalid_runtime_effort"
                _run_one_utterance()
                st_cfg_err = daemon.handle_control({"cmd": "status"})
                ref_cfg_err = st_cfg_err["pipeline"]["refiner"]
                self.assertFalse(ref_cfg_err["ready"])
                self.assertEqual(ref_cfg_err["codex_cli_state"], "error")
                self.assertEqual(ref_cfg_err["status_category"], "config_error")
            finally:
                daemon.close()

    def test_daemon_sync_ignores_retired_refiner_and_non_codex_pipeline(self) -> None:
        from agent_voice_input.daemon import VoiceInputDaemon

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {
                "HOME": str(td_path),
                "PATH": "",
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-asr-key",
            }
            cfg = Config(refiner=RefinerConfig(provider="codex-cli"))
            d = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=td_path / "rt",
                platform=_MinimalStubPlatform(),
                asr_provider=_MinimalStubAsr(),
            )
            retired = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                # Active pipeline starts ready=True
                self.assertTrue(d.active_pipeline["refiner"]["ready"])
                before_snap = dict(d.active_pipeline)

                # Late sync from a retired/different CodexCliRefiner instance must NOT clobber active_pipeline
                retired._record_runtime_status(
                    ready=False,
                    state="error",
                    status_category="usage_limit",
                    reason="stale retired failure",
                )
                d._sync_codex_cli_pipeline_status(retired)
                self.assertEqual(d.active_pipeline, before_snap)

                # Non-codex-cli active_pipeline must NOT be modified
                assert isinstance(d.refiner, CodexCliRefiner)
                d.refiner._record_runtime_status(
                    ready=False,
                    state="error",
                    status_category="auth_error",
                    reason="should not leak",
                )
                d.active_pipeline["refiner"]["provider"] = "chatgpt"
                chat_snap = dict(d.active_pipeline["refiner"])
                d._sync_codex_cli_pipeline_status(d.refiner)
                self.assertEqual(d.active_pipeline["refiner"], chat_snap)

                # Bypassed codex-cli pipeline must NOT be modified
                d.active_pipeline["refiner"]["provider"] = "codex-cli"
                d.active_pipeline["refiner"]["bypassed"] = True
                bypassed_snap = dict(d.active_pipeline["refiner"])
                d._sync_codex_cli_pipeline_status(d.refiner)
                self.assertEqual(d.active_pipeline["refiner"], bypassed_snap)

                # Mock refiner returning non-CodexRuntimeStatus is ignored safely
                d.active_pipeline["refiner"]["bypassed"] = False
                mock_ref = mock.Mock()
                old_active = d.refiner
                d.refiner = mock_ref  # type: ignore[assignment]
                snap_before_mock = dict(d.active_pipeline)
                d._sync_codex_cli_pipeline_status(mock_ref)
                self.assertEqual(d.active_pipeline, snap_before_mock)
                d.refiner = old_active
            finally:
                retired.close()
                d.close()

    def test_cli_common_format_codex_cli_status_category_and_legacy_snapshots(self) -> None:
        from agent_voice_input import cli_common as cli_common_mod

        def _make_pipe(ref_fields: dict[str, object]) -> dict[str, object]:
            return {
                "asr": {"provider": "dashscope", "model": "qwen3-asr-flash", "ready": True},
                "refiner": {
                    "configured_provider": "codex-cli",
                    "provider": "codex-cli",
                    "model": "gpt-6.1-terra",
                    "ready": False,
                    **ref_fields,
                },
            }

        runtime_cases: list[tuple[dict[str, object], str]] = [
            ({"codex_cli_state": "error", "status_category": "usage_limit"}, "ChatGPT usage limit reached"),
            ({"codex_cli_state": "error", "status_category": "config_error"}, "Codex CLI config error"),
            ({"codex_cli_state": "error", "status_category": "config_conflict"}, "config conflict"),
            ({"codex_cli_state": "missing_cli", "status_category": "missing_cli"}, "codex CLI not found"),
            ({"codex_cli_state": "not_logged_in", "status_category": "auth_error"}, "not logged in; run 'codex login'"),
            (
                {"codex_cli_state": "other_auth", "status_category": "auth_error"},
                "Codex CLI uses API key, not ChatGPT subscription",
            ),
            ({"codex_cli_state": "error", "status_category": "auth_error"}, "authentication failed; run 'codex login'"),
            ({"codex_cli_state": "error", "status_category": "unavailable"}, "refiner unavailable"),
            ({"codex_cli_state": "error", "status_category": "custom_cat"}, "runtime error (custom_cat)"),
        ]
        for fields, expected in runtime_cases:
            with self.subTest(runtime=fields):
                rows = cli_common_mod._format_pipeline_rows(_make_pipe(fields))
                self.assertTrue(any(expected in r for r in rows), (fields, rows))
                self.assertFalse(any("status probe failed" in r for r in rows), (fields, rows))

        # Legacy snapshots without `status_category` keep exact backward-compatible messages
        legacy_cases: list[tuple[dict[str, object], str]] = [
            ({"codex_cli_state": "missing_cli"}, "codex CLI not found"),
            ({"codex_cli_state": "not_logged_in"}, "not logged in; run 'codex login'"),
            ({"codex_cli_state": "other_auth"}, "Codex CLI uses API key, not ChatGPT subscription"),
            ({"codex_cli_state": "skipped"}, "probe skipped in isolated env"),
            ({"codex_cli_state": "error"}, "status probe failed"),
            ({}, "status probe failed"),
        ]
        for fields, expected in legacy_cases:
            with self.subTest(legacy=fields):
                rows = cli_common_mod._format_pipeline_rows(_make_pipe(fields))
                self.assertTrue(any(expected in r for r in rows), (fields, rows))

    def test_prewarm_cooldown_blocks_prepare_session_for_persistent_failures_and_expires(self) -> None:
        from agent_voice_input import refiner_codex_cli as codex_mod

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            now = [100.0]
            ref = CodexCliRefiner(
                cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: now[0]
            )
            orig_run_prewarm = ref._run_prewarm
            prewarm_done = threading.Event()

            def _tracked_prewarm() -> None:
                try:
                    orig_run_prewarm()
                finally:
                    prewarm_done.set()

            def _spawn_count() -> int:
                return sum(1 for ev in _read_log(log_path) if ev.get("event") == "spawn")

            try:
                cases = ("missing_cli", "auth_error", "config_error")
                for category in cases:
                    with self.subTest(category=category):
                        ref.evict_connections()
                        base_t = now[0]
                        if category == "missing_cli":
                            with mock.patch.object(codex_mod, "inspect_codex_bin", return_value=(None, None)):
                                res = ref.refine("trigger missing cli", session_key=f"s-{category}")
                            self.assertEqual(res.used_fallback, "asr_draft")
                        elif category == "auth_error":
                            cfg_path.write_text(
                                json.dumps({"account_type": "none"}), encoding="utf-8"
                            )
                            res = ref.refine("trigger auth error", session_key=f"s-{category}")
                            self.assertEqual(res.used_fallback, "asr_draft")
                        else:
                            cfg_path.write_text(
                                json.dumps({"model_provider": "custom"}), encoding="utf-8"
                            )
                            res = ref.refine("trigger config error", session_key=f"s-{category}")
                            self.assertEqual(res.used_fallback, "asr_draft")

                        rt = ref.runtime_status()
                        assert rt is not None
                        self.assertFalse(rt.ready)
                        self.assertEqual(rt.status_category, category)
                        self.assertEqual(ref._prewarm_retry_after, base_t + _PREWARM_COOLDOWN_SEC)

                        # Restore healthy fake-codex config while still within 30s cooldown
                        cfg_path.write_text(
                            json.dumps({"login_mode": "chatgpt"}), encoding="utf-8"
                        )
                        spawns_before = _spawn_count()
                        thread_creations = 0
                        real_thread = codex_mod.threading.Thread

                        def _counting_thread(*args, **kwargs):
                            nonlocal thread_creations
                            thread_creations += 1
                            return real_thread(*args, **kwargs)

                        with mock.patch.object(codex_mod.threading, "Thread", side_effect=_counting_thread):
                            for offset in (0.0, 15.0, _PREWARM_COOLDOWN_SEC - 0.01):
                                now[0] = base_t + offset
                                ref.prepare_session(f"s-blocked-{category}-{offset}")

                        self.assertEqual(thread_creations, 0)
                        self.assertEqual(_spawn_count(), spawns_before)
                        self.assertEqual(ref._prewarm_active, 0)
                        self.assertEqual(ref._prewarm_threads, set())

                        # Once 30s cooldown expires, prepare_session() automatically resumes spawning
                        now[0] = base_t + _PREWARM_COOLDOWN_SEC
                        prewarm_done.clear()
                        with mock.patch.object(ref, "_run_prewarm", side_effect=_tracked_prewarm):
                            ref.prepare_session(f"s-expired-{category}")
                            self.assertTrue(
                                prewarm_done.wait(timeout=5.0),
                                f"prewarm did not complete after cooldown expiry for {category}",
                            )
                        self.assertEqual(_spawn_count(), spawns_before + 1)
                        self.assertIsNotNone(ref._worker)
                        assert ref._worker is not None
                        self.assertTrue(ref._worker.is_alive())
                        now[0] += 10.0
            finally:
                ref.close()

    def test_prewarm_cooldown_bypassed_and_cleared_by_refine_and_probe_ping(self) -> None:
        from agent_voice_input import refiner_codex_cli as codex_mod

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            now = [200.0]
            ref = CodexCliRefiner(
                cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: now[0]
            )
            orig_run_prewarm = ref._run_prewarm
            prewarm_done = threading.Event()

            def _tracked_prewarm() -> None:
                try:
                    orig_run_prewarm()
                finally:
                    prewarm_done.set()

            def _spawn_count() -> int:
                return sum(1 for ev in _read_log(log_path) if ev.get("event") == "spawn")

            try:
                # 1. auth_error sets 30s cooldown; refine() bypasses it at t+5s and clears cooldown on success
                cfg_path.write_text(json.dumps({"account_type": "none"}), encoding="utf-8")
                r_fail = ref.refine("auth fail", session_key="s-auth-fail")
                self.assertEqual(r_fail.used_fallback, "asr_draft")
                self.assertEqual(ref._prewarm_retry_after, 200.0 + _PREWARM_COOLDOWN_SEC)

                cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                now[0] = 205.0
                with mock.patch.object(
                    codex_mod.threading, "Thread", side_effect=AssertionError("should not spawn prewarm")
                ):
                    ref.prepare_session("s-still-cooled-1")

                r_ok = ref.refine("recover via refine", session_key="s-recover")
                self.assertEqual(r_ok.used_fallback, "")
                self.assertEqual(ref._prewarm_retry_after, 0.0)
                rt_ok = ref.runtime_status()
                assert rt_ok is not None and rt_ok.ready

                # Evict idle worker so prepare_session() must spawn; still at t=205s (< 230s), should run immediately
                ref.evict_connections()
                spawns_before = _spawn_count()
                prewarm_done.clear()
                with mock.patch.object(ref, "_run_prewarm", side_effect=_tracked_prewarm):
                    ref.prepare_session("s-after-refine-clear")
                    self.assertTrue(prewarm_done.wait(timeout=5.0), "prewarm did not resume after refine()")
                self.assertEqual(_spawn_count(), spawns_before + 1)

                # 2. config_error sets 30s cooldown; probe_ping(allow_inference=False) bypasses & clears cooldown
                ref.evict_connections()
                now[0] = 210.0
                cfg_path.write_text(json.dumps({"model_provider": "custom"}), encoding="utf-8")
                r_cfg = ref.refine("config fail", session_key="s-cfg-fail")
                self.assertEqual(r_cfg.used_fallback, "asr_draft")
                self.assertEqual(ref._prewarm_retry_after, 210.0 + _PREWARM_COOLDOWN_SEC)

                cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                now[0] = 215.0
                with mock.patch.object(
                    codex_mod.threading, "Thread", side_effect=AssertionError("should not spawn prewarm")
                ):
                    ref.prepare_session("s-still-cooled-2")

                st_hs, _ms_hs, _detail_hs = ref.probe_ping(allow_inference=False)
                self.assertEqual(st_hs, "OK")
                self.assertEqual(ref._prewarm_retry_after, 0.0)

                spawns_before = _spawn_count()
                prewarm_done.clear()
                with mock.patch.object(ref, "_run_prewarm", side_effect=_tracked_prewarm):
                    ref.prepare_session("s-after-probe-hs-clear")
                    self.assertTrue(
                        prewarm_done.wait(timeout=5.0), "prewarm did not resume after probe_ping(handshake)"
                    )
                self.assertEqual(_spawn_count(), spawns_before + 1)

                # 3. missing_cli sets 30s cooldown; probe_ping(allow_inference=True) bypasses & clears cooldown
                ref.evict_connections()
                now[0] = 220.0
                with mock.patch.object(codex_mod, "inspect_codex_bin", return_value=(None, None)):
                    r_miss = ref.refine("missing fail", session_key="s-miss-fail")
                self.assertEqual(r_miss.used_fallback, "asr_draft")
                self.assertEqual(ref._prewarm_retry_after, 220.0 + _PREWARM_COOLDOWN_SEC)

                now[0] = 225.0
                st_live, _ms_live, _detail_live = ref.probe_ping(allow_inference=True)
                self.assertEqual(st_live, "OK")
                self.assertEqual(ref._prewarm_retry_after, 0.0)

                spawns_before = _spawn_count()
                prewarm_done.clear()
                with mock.patch.object(ref, "_run_prewarm", side_effect=_tracked_prewarm):
                    ref.prepare_session("s-after-probe-live-clear")
                    self.assertTrue(
                        prewarm_done.wait(timeout=5.0), "prewarm did not resume after probe_ping(live)"
                    )
                self.assertEqual(_spawn_count(), spawns_before + 1)
            finally:
                ref.close()

    def test_prewarm_cooldown_not_triggered_by_transient_cancel_or_usage_limit(self) -> None:
        from agent_voice_input.refiner_codex_cli import _CodexCliRpcError

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            now = [300.0]
            ref = CodexCliRefiner(
                cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: now[0]
            )
            orig_run_prewarm = ref._run_prewarm
            prewarm_done = threading.Event()

            def _tracked_prewarm() -> None:
                try:
                    orig_run_prewarm()
                finally:
                    prewarm_done.set()

            def _spawn_count() -> int:
                return sum(1 for ev in _read_log(log_path) if ev.get("event") == "spawn")

            def _assert_prewarm_runs(label: str) -> None:
                ref.evict_connections()
                spawns_before = _spawn_count()
                prewarm_done.clear()
                with mock.patch.object(ref, "_run_prewarm", side_effect=_tracked_prewarm):
                    ref.prepare_session(f"s-{label}")
                    self.assertTrue(
                        prewarm_done.wait(timeout=5.0), f"prewarm unexpectedly blocked after {label}"
                    )
                self.assertEqual(_spawn_count(), spawns_before + 1)

            try:
                # 1. Transient failure does NOT set cooldown
                cfg_path.write_text(
                    json.dumps({"turn_behavior": "turn_failed_transient"}), encoding="utf-8"
                )
                r_tr = ref.refine("transient fail", session_key="s-transient")
                self.assertEqual(r_tr.used_fallback, "asr_draft")
                self.assertEqual(ref._prewarm_retry_after, 0.0)
                cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                _assert_prewarm_runs("transient")

                # 2. Cancelled refine (including race with persistent auth_error) does NOT set cooldown
                tok_pre = CancelToken()
                tok_pre.cancel("cancelled")
                r_c1 = ref.refine("pre cancelled", session_key="s-c1", cancel_token=tok_pre)
                self.assertEqual(r_c1.used_fallback, "cancelled")
                self.assertEqual(ref._prewarm_retry_after, 0.0)

                tok_race = CancelToken()

                def _auth_fail_and_cancel(*_args, **_kwargs):
                    tok_race.cancel("cancelled")
                    raise _CodexCliRpcError("auth failed", source="auth", cli_state="not_logged_in")

                with mock.patch.object(ref, "_run_app_server_session", side_effect=_auth_fail_and_cancel):
                    r_c2 = ref.refine("cancel race auth", session_key="s-c2", cancel_token=tok_race)
                self.assertEqual(r_c2.used_fallback, "cancelled")
                self.assertEqual(ref._prewarm_retry_after, 0.0)
                _assert_prewarm_runs("cancel")

                # 3. usage_limit updates runtime_status but does NOT set prewarm cooldown
                ref.evict_connections()
                cfg_path.write_text(
                    json.dumps({"turn_behavior": "turn_failed_usage_limit"}), encoding="utf-8"
                )
                r_ul = ref.refine("usage limit", session_key="s-ul")
                self.assertEqual(r_ul.used_fallback, "asr_draft")
                rt_ul = ref.runtime_status()
                assert rt_ul is not None
                self.assertFalse(rt_ul.ready)
                self.assertEqual(rt_ul.status_category, "usage_limit")
                self.assertEqual(ref._prewarm_retry_after, 0.0)
                cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                _assert_prewarm_runs("usage-limit")

                # 4. Stale expected_missing_seq update is rejected and leaves _prewarm_retry_after unchanged
                ok_applied = ref._record_runtime_status(
                    ready=False,
                    state="error",
                    status_category="auth_error",
                    reason="stale auth",
                    expected_missing_seq=999,
                )
                self.assertFalse(ok_applied)
                self.assertEqual(ref._prewarm_retry_after, 0.0)
            finally:
                ref.close()

    def test_stale_wake_cancel_from_prior_request_never_aborts_reused_worker_next_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, _log_path = _make_fake_codex(
                td_path,
                {"login_mode": "chatgpt", "turn_behavior": "slow_interruptible"},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                delayed_abort_a: list[object] = []

                class _CaptureAbortToken(CancelToken):
                    def register_abort(self, fn):
                        delayed_abort_a.append(fn)
                        return super().register_abort(lambda: None)

                tok_a = _CaptureAbortToken()
                turn1_ready = threading.Event()
                orig_spawn = ref._spawn_worker

                def _tracked_spawn(*, codex_bin: str, empty_dir: Path):
                    w = orig_spawn(codex_bin=codex_bin, empty_dir=empty_dir)
                    orig_get = w.events.get
                    saw_turn_resp = [False]

                    def _spy_get(*args, **kwargs):
                        if saw_turn_resp[0]:
                            turn1_ready.set()
                        item = orig_get(*args, **kwargs)
                        if (
                            isinstance(item, tuple)
                            and len(item) == 2
                            and item[0] == "stdout"
                            and isinstance(item[1], str)
                            and '"inProgress"' in item[1]
                        ):
                            saw_turn_resp[0] = True
                        return item

                    w.events.get = _spy_get  # type: ignore[method-assign]
                    return w

                res_a_box: list[RefinerResult] = []
                err_a_box: list[BaseException] = []

                def _run_req_a() -> None:
                    try:
                        res_a_box.append(
                            ref.refine("request A slow", session_key="s-a", cancel_token=tok_a)
                        )
                    except BaseException as exc:
                        err_a_box.append(exc)

                with mock.patch.object(ref, "_spawn_worker", side_effect=_tracked_spawn):
                    th_a = threading.Thread(target=_run_req_a, daemon=True)
                    th_a.start()
                    self.assertTrue(turn1_ready.wait(timeout=5.0), "request A did not enter turn wait loop")
                    # Cancel request A without running its abort callback yet; A exits gracefully and keeps worker.
                    tok_a.cancel("cancelled")
                    th_a.join(timeout=5.0)
                    self.assertFalse(th_a.is_alive(), "request A did not finish graceful cancel")

                self.assertEqual(err_a_box, [])
                self.assertEqual(len(res_a_box), 1)
                self.assertEqual(res_a_box[0].used_fallback, "cancelled")
                self.assertEqual(len(delayed_abort_a), 1)
                worker_a = ref._worker
                self.assertIsNotNone(worker_a)
                assert worker_a is not None
                self.assertTrue(worker_a.is_alive())

                # Switch fake server to normal completion for request B on the reused worker.
                cfg_path.write_text(
                    json.dumps({"login_mode": "chatgpt", "turn_behavior": "ok"}),
                    encoding="utf-8",
                )

                # Wrap worker_a.wake_cancel, _write_json_line, and events.get so request A's delayed
                # _on_abort fires both during request B's turn/start RPC and during B's turn wait loop.
                captured_owners: list[object] = []
                orig_wake_cancel = worker_a.wake_cancel

                def _spy_wake_cancel(owner=None):
                    captured_owners.append(owner)
                    return orig_wake_cancel(owner)

                worker_a.wake_cancel = _spy_wake_cancel  # type: ignore[method-assign]
                orig_write_b = worker_a._write_json_line
                fired_rpc_b = [False]
                fired_turn_b = [False]

                def _inject_stale_cancel_on_turn_start(payload, *args, **kwargs):
                    ok = orig_write_b(payload, *args, **kwargs)
                    if (
                        not fired_rpc_b[0]
                        and isinstance(payload, dict)
                        and payload.get("method") == "turn/start"
                    ):
                        fired_rpc_b[0] = True
                        delayed_fn = delayed_abort_a[0]
                        assert callable(delayed_fn)
                        delayed_fn()
                    return ok

                worker_a._write_json_line = _inject_stale_cancel_on_turn_start  # type: ignore[method-assign]
                orig_get_b = worker_a.events.get

                def _inject_stale_cancel_for_turn_loop(*args, **kwargs):
                    item = orig_get_b(*args, **kwargs)
                    if (
                        fired_rpc_b[0]
                        and not fired_turn_b[0]
                        and isinstance(item, tuple)
                        and len(item) == 2
                        and item[0] == "stdout"
                        and isinstance(item[1], str)
                        and '"inProgress"' in item[1]
                    ):
                        fired_turn_b[0] = True
                        delayed_fn = delayed_abort_a[0]
                        assert callable(delayed_fn)
                        delayed_fn()
                    return item

                worker_a.events.get = _inject_stale_cancel_for_turn_loop  # type: ignore[method-assign]

                tok_b = CancelToken()
                res_b = ref.refine("request B must succeed", session_key="s-b", cancel_token=tok_b)
                self.assertTrue(fired_rpc_b[0])
                self.assertTrue(fired_turn_b[0])
                self.assertEqual(len(captured_owners), 2)
                self.assertTrue(all(o is not None for o in captured_owners))
                self.assertEqual(res_b.used_fallback, "", f"unexpected fallback: {res_b.warning}")
                self.assertEqual(res_b.text, "Cleaned reply 2.")
                self.assertIs(ref._worker, worker_a)
                self.assertTrue(worker_a.is_alive())
            finally:
                ref.close()

    def test_prewarm_persistent_errors_trigger_cooldown_without_overwriting_runtime_status(self) -> None:
        from agent_voice_input import refiner_codex_cli as codex_mod

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, log_path = _make_fake_codex(td_path, {"login_mode": "chatgpt"})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            now = [500.0]
            ref = CodexCliRefiner(
                cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: now[0]
            )
            orig_run_prewarm = ref._run_prewarm
            prewarm_done = threading.Event()

            def _tracked_prewarm() -> None:
                try:
                    orig_run_prewarm()
                finally:
                    prewarm_done.set()

            def _spawn_count() -> int:
                return sum(1 for ev in _read_log(log_path) if ev.get("event") == "spawn")

            try:
                # 1. Missing CLI during prepare_session() arms 30s cooldown without touching runtime_status
                self.assertIsNone(ref.runtime_status())
                prewarm_done.clear()
                with (
                    mock.patch.object(codex_mod, "inspect_codex_bin", return_value=(None, None)),
                    mock.patch.object(ref, "_run_prewarm", side_effect=_tracked_prewarm),
                ):
                    ref.prepare_session("s-pw-missing")
                    self.assertTrue(prewarm_done.wait(timeout=5.0))
                self.assertEqual(ref._prewarm_retry_after, 500.0 + _PREWARM_COOLDOWN_SEC)
                self.assertIsNone(ref.runtime_status())

                # Within 30s cooldown, second prepare_session() short-circuits without spawning
                now[0] = 510.0
                with mock.patch.object(
                    codex_mod.threading, "Thread", side_effect=AssertionError("should not spawn during cooldown")
                ):
                    ref.prepare_session("s-pw-missing-cooled")

                # Formal refine() still bypasses prewarm cooldown and clears it on success
                r_ok1 = ref.refine("formal refine after missing prewarm", session_key="s-r1")
                self.assertEqual(r_ok1.used_fallback, "")
                self.assertEqual(ref._prewarm_retry_after, 0.0)
                baseline_rt = ref.runtime_status()
                assert baseline_rt is not None and baseline_rt.ready

                # 2. Persistent auth_error & config_error during prepare_session() arm 30s cooldown
                #    while preserving formal runtime_status and allowing formal refine() immediately
                for label, bad_cfg in (
                    ("auth_error", {"account_type": "none"}),
                    ("config_error", {"model_provider": "custom"}),
                ):
                    with self.subTest(prewarm_error=label):
                        ref.evict_connections()
                        now[0] += 100.0
                        base_t = now[0]
                        cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")
                        spawns_before = _spawn_count()
                        prewarm_done.clear()
                        with mock.patch.object(ref, "_run_prewarm", side_effect=_tracked_prewarm):
                            ref.prepare_session(f"s-pw-{label}")
                            self.assertTrue(prewarm_done.wait(timeout=5.0))
                        self.assertEqual(_spawn_count(), spawns_before + 1)
                        self.assertEqual(ref._prewarm_retry_after, base_t + _PREWARM_COOLDOWN_SEC)
                        self.assertEqual(ref.runtime_status(), baseline_rt)

                        # Restore healthy config; within 30s cooldown prepare_session() still short-circuits
                        cfg_path.write_text(json.dumps({"login_mode": "chatgpt"}), encoding="utf-8")
                        now[0] = base_t + 15.0
                        with mock.patch.object(
                            codex_mod.threading,
                            "Thread",
                            side_effect=AssertionError("should not spawn during prewarm cooldown"),
                        ):
                            ref.prepare_session(f"s-pw-{label}-cooled")
                        self.assertEqual(_spawn_count(), spawns_before + 1)

                        # Formal refine() bypasses cooldown and succeeds
                        r_rec = ref.refine(f"recover after {label}", session_key=f"s-rec-{label}")
                        self.assertEqual(r_rec.used_fallback, "")
                        self.assertEqual(ref._prewarm_retry_after, 0.0)
                        baseline_rt = ref.runtime_status()
                        assert baseline_rt is not None and baseline_rt.ready

                # 3. Transient prewarm error (503 overloaded) does NOT arm cooldown
                ref.evict_connections()
                now[0] += 100.0
                cfg_path.write_text(
                    json.dumps(
                        {
                            "account_rpc_error": {
                                "code": -32001,
                                "message": "Authentication service temporarily unavailable (503 overloaded)",
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                prewarm_done.clear()
                with mock.patch.object(ref, "_run_prewarm", side_effect=_tracked_prewarm):
                    ref.prepare_session("s-pw-transient")
                    self.assertTrue(prewarm_done.wait(timeout=5.0))
                self.assertEqual(ref._prewarm_retry_after, 0.0)
                self.assertEqual(ref.runtime_status(), baseline_rt)
            finally:
                ref.close()

    def test_account_read_confirmed_auth_rpc_error_maps_to_hud_and_doctor_login_hint(self) -> None:
        from agent_voice_input import cli_doctor as cli_doctor_mod
        from agent_voice_input.hud import _classify_upstream_error

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "account_rpc_error": {
                        "code": -32001,
                        "message": "not_logged_in: raw-secret-session-cookie-should-not-leak",
                    }
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("check account/read -32001 auth", session_key="s-acct-auth")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("authentication failed", res.warning)
                self.assertIn("-32001", res.warning)
                self.assertNotIn("raw-secret-session-cookie-should-not-leak", res.warning)
                rt = ref.runtime_status()
                assert rt is not None
                self.assertFalse(rt.ready)
                self.assertEqual(rt.state, "not_logged_in")
                self.assertEqual(rt.status_category, "auth_error")
                self.assertEqual(_classify_upstream_error(res.warning), "auth")

                st_ping, _ms_ping, detail_ping = ref.probe_ping(allow_inference=False)
                self.assertEqual(st_ping, "FAIL")
                self.assertIn("authentication failed", detail_ping)
                self.assertNotIn("raw-secret-session-cookie-should-not-leak", detail_ping)
                self.assertEqual(_classify_upstream_error(detail_ping), "auth")
                fix_hint = cli_doctor_mod._ping_failure_fix_hint(
                    detail_ping, provider="codex-cli", env=env, cfg=cfg
                )
                self.assertIsNotNone(fix_hint)
                assert fix_hint is not None
                self.assertIn("codex login", fix_hint)
                self.assertIn("agent-voice-input auth login", fix_hint)

                # Also verify structured HTTP 401 on account/read produces consistent auth classification
                cfg_path.write_text(
                    json.dumps(
                        {
                            "account_rpc_error": {
                                "code": 401,
                                "message": "secret-token-401-body",
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                st_401, _ms_401, detail_401 = ref.probe_ping(allow_inference=False)
                self.assertEqual(st_401, "FAIL")
                self.assertIn("authentication failed", detail_401)
                self.assertNotIn("secret-token-401-body", detail_401)
                self.assertEqual(_classify_upstream_error(detail_401), "auth")
                fix_401 = cli_doctor_mod._ping_failure_fix_hint(
                    detail_401, provider="codex-cli", env=env, cfg=cfg
                )
                self.assertIsNotNone(fix_401)
                assert fix_401 is not None
                self.assertIn("codex login", fix_401)
            finally:
                ref.close()


class TestPipelineSnapshot(unittest.TestCase):
    """Unit tests for the composed ``refiner.resolve_pipeline_snapshot`` entry point."""

    def test_resolve_pipeline_snapshot_single_call_and_lazy_explain(self) -> None:
        from agent_voice_input import config as cfg_mod
        from agent_voice_input import refiner_codex_cli as codex_cli_mod
        from agent_voice_input.refiner import PipelineSnapshot, resolve_pipeline_snapshot

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            fake_bin, _, _ = _make_fake_codex(home, {"login_mode": "chatgpt"})
            env = {
                "HOME": str(home),
                "PATH": "",
                "CODEX_BIN": str(fake_bin),
                "DASHSCOPE_API_KEY": "sk-dash-snap-test",
            }
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            with (
                mock.patch.object(
                    cfg_mod,
                    "inspect_chatgpt_oauth_status",
                    wraps=cfg_mod.inspect_chatgpt_oauth_status,
                ) as mock_oauth,
                mock.patch.object(
                    codex_cli_mod,
                    "resolve_codex_cli_status",
                    wraps=codex_cli_mod.resolve_codex_cli_status,
                ) as mock_codex,
                mock.patch.object(
                    cfg_mod,
                    "explain_pipeline_selection",
                    wraps=cfg_mod.explain_pipeline_selection,
                ) as mock_explain,
            ):
                snap = resolve_pipeline_snapshot(cfg, env=env)
                self.assertIsInstance(snap, PipelineSnapshot)
                self.assertEqual(snap.provider, "codex-cli")
                self.assertEqual(mock_oauth.call_count, 1)
                self.assertEqual(mock_codex.call_count, 1)
                self.assertEqual(mock_explain.call_count, 0)

                pipe = snap.explain(cfg, env)
                self.assertEqual(mock_oauth.call_count, 1)
                self.assertEqual(mock_codex.call_count, 1)
                self.assertEqual(mock_explain.call_count, 1)
                self.assertEqual(pipe["refiner"]["provider"], "codex-cli")
                self.assertTrue(pipe["refiner"]["ready"])
                self.assertEqual(pipe["refiner"]["codex_cli_state"], "chatgpt")

    def test_resolve_pipeline_snapshot_precomputed_oauth_short_circuits_disk_read(self) -> None:
        from agent_voice_input import config as cfg_mod
        from agent_voice_input.refiner import resolve_pipeline_snapshot

        with tempfile.TemporaryDirectory() as td:
            env = {
                "HOME": td,
                "PATH": "",
                "DEEPSEEK_API_KEY": "sk-ds-precomputed-oauth",
            }
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            preset_oauth = {
                "exists": True,
                "active_profile": "default",
                "profile": "default",
                "status": "connected",
                "corrupted": False,
                "connected": True,
                "permissions_ok": True,
                "has_required_scope": True,
                "storage_error": "",
                "account_sub": "sub-preset-123",
                "account_email_masked": "u***@example.com",
            }
            with mock.patch.object(
                cfg_mod,
                "inspect_chatgpt_oauth_status",
                side_effect=AssertionError("must not re-read OAuth store when oauth_status is passed"),
            ):
                snap = resolve_pipeline_snapshot(cfg, env=env, oauth_status=preset_oauth)
                self.assertEqual(snap.provider, "chatgpt")
                self.assertIs(snap.oauth_status, preset_oauth)
                self.assertIsNone(snap.codex_cli_status)
                pipe = snap.explain(cfg, env)
                self.assertEqual(pipe["refiner"]["provider"], "chatgpt")
                self.assertTrue(pipe["refiner"]["ready"])

    def test_pipeline_snapshot_repr_redacts_creds_and_oauth_status(self) -> None:
        from agent_voice_input.refiner import resolve_pipeline_snapshot

        secret_key = "sk-super-secret-deepseek-value-9999"
        secret_sub = "sub-private-oauth-identity-7777"
        secret_email = "private-user@example.org"
        env = {
            "HOME": "/nonexistent-home-repr-test",
            "PATH": "",
            "DEEPSEEK_API_KEY": secret_key,
        }
        cfg = Config(refiner=RefinerConfig(provider="deepseek"))
        preset_oauth = {
            "exists": True,
            "status": "connected",
            "connected": True,
            "account_sub": secret_sub,
            "account_email_masked": secret_email,
        }
        snap = resolve_pipeline_snapshot(cfg, env=env, oauth_status=preset_oauth)
        rendered = repr(snap)
        self.assertIn("provider='deepseek'", rendered)
        self.assertNotIn(secret_key, rendered)
        self.assertNotIn(secret_sub, rendered)
        self.assertNotIn(secret_email, rendered)
        self.assertNotIn("creds=", rendered)
        self.assertNotIn("oauth_status=", rendered)

    def test_resolve_pipeline_snapshot_auto_codex_cli_fail_closed_and_explain_override(self) -> None:
        from agent_voice_input import refiner_codex_cli as codex_cli_mod
        from agent_voice_input.refiner import resolve_pipeline_snapshot

        with tempfile.TemporaryDirectory() as td:
            env = {
                "HOME": td,
                "PATH": "",
                "DASHSCOPE_API_KEY": "sk-dash-paid",
                "DEEPSEEK_API_KEY": "sk-deepseek-paid-must-not-bill",
            }
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            err_status = {
                "state": "error",
                "bin": "/usr/local/bin/codex",
                "reason": "codex login status timed out",
            }
            with mock.patch.object(
                codex_cli_mod, "resolve_codex_cli_status", return_value=err_status
            ) as mock_probe:
                snap = resolve_pipeline_snapshot(cfg, env=env)
                self.assertEqual(mock_probe.call_count, 1)
                self.assertEqual(snap.provider, "codex-cli")
                self.assertEqual(snap.codex_cli_status, err_status)

                pipe = snap.explain(cfg, env)
                self.assertEqual(pipe["refiner"]["provider"], "codex-cli")
                self.assertFalse(pipe["refiner"]["ready"])
                self.assertEqual(pipe["refiner"]["codex_cli_state"], "error")

                pipe_override = snap.explain(cfg, env, resolved_provider="off")
                self.assertEqual(pipe_override["refiner"]["provider"], "off")
                self.assertEqual(pipe_override["refiner"]["api"], "off")

    def test_cli_doctor_reuses_snapshot_oauth_status_without_second_disk_read(self) -> None:
        import contextlib
        import io
        from agent_voice_input import cli_doctor as doctor_mod
        from agent_voice_input import config as cfg_mod

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_oauth_store_for_test(home, status="connected")
            env = {
                "HOME": str(home),
                "PATH": "",
                "DASHSCOPE_API_KEY": "sk-dash-doctor-once",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(home / "rt"),
            }
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            buf = io.StringIO()
            with (
                mock.patch("agent_voice_input.cli_doctor._doctor_check_env_and_ffmpeg"),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_platform"),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_hotwords"),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_daemon_and_session"),
                mock.patch("agent_voice_input.cli_doctor._doctor_check_remote_ssh"),
                mock.patch.object(
                    cfg_mod,
                    "inspect_chatgpt_oauth_status",
                    wraps=cfg_mod.inspect_chatgpt_oauth_status,
                ) as mock_oauth,
                contextlib.redirect_stdout(buf),
            ):
                doctor_mod._cmd_doctor(cfg, env, as_json=True)
            self.assertEqual(
                mock_oauth.call_count,
                1,
                f"expected cli_doctor to inspect ChatGPT OAuth store once, got {mock_oauth.call_count}",
            )
            doc = json.loads(buf.getvalue())
            self.assertEqual(doc["pipeline"]["refiner"]["provider"], "chatgpt")
            self.assertTrue(doc["pipeline"]["refiner"]["ready"])

            # Standalone _doctor_check_refiner fallback when st.oauth_status is None
            creds = cfg_mod.resolve_credentials(cfg, env)
            st = doctor_mod._DoctorState(
                cfg=cfg,
                env=env,
                creds=creds,
                rt_dir=home / "rt",
                as_json=True,
                all_secrets=tuple(creds.all_secret_values()),
                oauth_status=None,
                pipeline=doc["pipeline"],
            )
            with mock.patch.object(
                cfg_mod,
                "inspect_chatgpt_oauth_status",
                wraps=cfg_mod.inspect_chatgpt_oauth_status,
            ) as mock_fallback:
                doctor_mod._doctor_check_refiner(st)
            self.assertEqual(mock_fallback.call_count, 1)


class TestCodexCliConfigOverrideResilience(unittest.TestCase):
    """Tests for 0.178.0 `-c` compatibility, optional feature auto-pruning, and fail-closed core keys."""

    def test_default_cmd_omits_pets_and_separates_required_vs_optional(self) -> None:
        self.assertNotIn("pets", _CODEX_DISABLED_FEATURES)
        self.assertEqual(len(_CODEX_REQUIRED_CONFIG_OVERRIDES), 16)
        self.assertEqual(_CODEX_DISABLED_FEATURES, ("sleep_tool", "goals", "tool_suggest"))

        mandatory_security_features = (
            "hooks",
            "plugins",
            "apps",
            "shell_tool",
            "shell_snapshot",
            "view_image",
            "image_generation",
            "browser_use",
            "computer_use",
        )
        for sec_feat in mandatory_security_features:
            self.assertNotIn(sec_feat, _CODEX_DISABLED_FEATURES)
            self.assertIn(f"features.{sec_feat}=false", _CODEX_REQUIRED_CONFIG_OVERRIDES)

        cmd = _codex_build_app_server_cmd("/usr/bin/codex")
        self.assertNotIn("features.pets=false", cmd)
        c_vals = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-c"]
        for req in _CODEX_REQUIRED_CONFIG_OVERRIDES:
            self.assertIn(req, c_vals)
        for feat in _CODEX_DISABLED_FEATURES:
            self.assertIn(f"features.{feat}=false", c_vals)

        # Attempting to prune mandatory security/side-effect features has zero effect; optional flags are pruned.
        pruned_cmd = _codex_build_app_server_cmd(
            "/usr/bin/codex",
            pruned_features={
                "hooks",
                "shell_snapshot",
                "view_image",
                "image_generation",
                "goals",
                "tool_suggest",
            },
        )
        pruned_c_vals = [
            pruned_cmd[i + 1] for i in range(len(pruned_cmd) - 1) if pruned_cmd[i] == "-c"
        ]
        for req in _CODEX_REQUIRED_CONFIG_OVERRIDES:
            self.assertIn(req, pruned_c_vals)
        self.assertNotIn("features.goals=false", pruned_c_vals)
        self.assertNotIn("features.tool_suggest=false", pruned_c_vals)
        self.assertIn("features.sleep_tool=false", pruned_c_vals)
        self.assertIn("features.hooks=false", pruned_c_vals)
        self.assertIn("features.shell_snapshot=false", pruned_c_vals)
        self.assertIn("features.view_image=false", pruned_c_vals)
        self.assertIn("features.image_generation=false", pruned_c_vals)

        self.assertEqual(_codex_extract_unknown_config_fields(""), ())
        self.assertEqual(
            _codex_extract_unknown_config_fields(
                "Error: unknown configuration field `features.pets` for -c/--config. "
                "Use a dedicated flag or set the key in config.toml.\n"
            ),
            ("features.pets",),
        )
        self.assertEqual(
            _codex_extract_unknown_config_fields(
                "Error: unknown configuration field features.goals for -c/--config\n"
                "Error: unknown configuration field 'features.goals' for -c/--config\n"
                'Error: unknown configuration field "model_provider" in -c/--config override.\n'
            ),
            ("features.goals", "model_provider"),
        )
        # Non-`-c/--config` warnings, malformed/truncated suffixes, and unclosed/mismatched quotes must not match.
        for bad_line in (
            "WARN unknown configuration field `features.hooks` in config.toml",
            'Error: unknown configuration field "model_provider"',
            "Error: unknown configuration field `features.goals/obsolete` for -c/--config.",
            "Error: unknown configuration field features.goals/obsolete for -c/--config.",
            "Error: unknown configuration field features.goals:bad for -c/--config.",
            "Error: unknown configuration field `features.goals for -c/--config.",
            "Error: unknown configuration field `features.goals",
            "Error: unknown configuration field `features.goals' for -c/--config.",
            "Error: unknown configuration field `features.goals` for -c/--config-other.",
        ):
            self.assertEqual(_codex_extract_unknown_config_fields(bad_line), (), bad_line)

    def test_required_security_features_rejected_fail_closed_without_retry(self) -> None:
        for req_field in (
            "features.hooks",
            "features.shell_snapshot",
            "features.view_image",
            "features.image_generation",
        ):
            with self.subTest(req_field=req_field), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, log_path = _make_fake_codex(
                    td_path,
                    {"reject_config_fields": [req_field]},
                )
                env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
                ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
                try:
                    res = ref.refine(f"{req_field} draft", session_key=f"sess-{req_field}")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertIn(req_field, res.warning)
                    rt = ref.runtime_status()
                    self.assertIsNotNone(rt)
                    assert rt is not None
                    self.assertFalse(rt.ready)
                    self.assertEqual(rt.state, "error")
                    self.assertEqual(rt.status_category, "config_error")
                    spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                    self.assertEqual(len(spawns), 1)
                    self.assertEqual(ref._get_pruned_disabled_features(str(fake_bin)), frozenset())
                finally:
                    ref.close()

    def test_malformed_or_non_cli_config_stderr_never_prunes_or_caches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "reject_stderr_lines": [
                        "WARN unknown configuration field `features.hooks` in config.toml",
                        "Error: unknown configuration field `features.goals/obsolete` for -c/--config.",
                        "Error: unknown configuration field `features.goals",
                    ]
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("malformed stderr draft", session_key="sess-malformed")
                self.assertEqual(res.used_fallback, "asr_draft")
                spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 1)
                self.assertEqual(ref._get_pruned_disabled_features(str(fake_bin)), frozenset())
                self.assertIsNone(ref.runtime_status())
            finally:
                ref.close()

    def test_undrained_stderr_never_triggers_optional_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {"reject_config_fields": ["features.goals"]},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                with mock.patch.object(
                    _CodexCliWorker,
                    "get_unknown_config_fields",
                    return_value=(("features.goals",), False),
                ):
                    res = ref.refine("undrained stderr draft", session_key="sess-undrained")
                self.assertEqual(res.used_fallback, "asr_draft")
                spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 1)
                self.assertEqual(ref._get_pruned_disabled_features(str(fake_bin)), frozenset())
            finally:
                ref.close()

    def test_long_stderr_over_200_lines_preserves_early_required_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            stderr_lines = [
                "Error: unknown configuration field `notify` for -c/--config.",
                *(f"WARN startup diagnostic noise line {idx}" for idx in range(205)),
                "Error: unknown configuration field `features.goals` for -c/--config.",
            ]
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {"reject_stderr_lines": stderr_lines},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("long stderr draft", session_key="sess-long-stderr")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("notify", res.warning)
                rt = ref.runtime_status()
                self.assertIsNotNone(rt)
                assert rt is not None
                self.assertEqual(rt.status_category, "config_error")
                spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 1)
                self.assertEqual(ref._get_pruned_disabled_features(str(fake_bin)), frozenset())
            finally:
                ref.close()

    def test_pre_init_early_eof_with_delayed_nonzero_exit_recovers_optional_feature(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "reject_config_fields": ["features.goals"],
                    "early_eof_delay_sec": 0.45,
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING") as cm:
                    res = ref.refine("delayed eof draft", session_key="sess-delayed-eof")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Cleaned reply 1.")
                self.assertIn("features.goals", "\n".join(cm.output))
                spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 2)
                self.assertIn("features.goals=false", spawns[0]["argv"])
                self.assertNotIn("features.goals=false", spawns[1]["argv"])
                self.assertEqual(ref._get_pruned_disabled_features(str(fake_bin)), frozenset({"goals"}))
            finally:
                ref.close()

    def test_early_eof_hanging_process_killed_by_stop_never_prunes_or_caches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "reject_config_fields": ["features.goals"],
                    "early_eof_hang_sec": 10.0,
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("hanging eof draft", session_key="sess-hang-eof")
                self.assertEqual(res.used_fallback, "asr_draft")
                spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 1)
                self.assertEqual(ref._get_pruned_disabled_features(str(fake_bin)), frozenset())
                self.assertIsNone(ref.runtime_status())
            finally:
                ref.close()

    def test_signal_exit_short_budget_and_cleanup_cancel_never_pollute_pruned_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1. Natural termination by signal (returncode < 0) must not prune or cache
            #    (POSIX only; Windows TerminateProcess returns positive exit code 15, not < 0).
            if os.name != "nt":
                dir_sig = td_path / "sig"
                dir_sig.mkdir()
                fake_sig, _cfg_sig, log_sig = _make_fake_codex(
                    dir_sig,
                    {
                        "reject_config_fields": ["features.goals"],
                        "reject_exit_with_sigterm": True,
                    },
                )
                env_sig = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_sig)}
                cfg_sig = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
                ref_sig = CodexCliRefiner(cfg_sig, env=env_sig, runtime_dir=td_path / "rt-sig")
                try:
                    res_sig = ref_sig.refine("sigterm draft", session_key="sess-sig")
                    self.assertEqual(res_sig.used_fallback, "asr_draft")
                    self.assertEqual(len([e for e in _read_log(log_sig) if e["event"] == "spawn"]), 1)
                    self.assertEqual(ref_sig._get_pruned_disabled_features(str(fake_sig)), frozenset())
                finally:
                    ref_sig.close()

            # 2. Short request budget: keep a generous cold-start budget, then tighten remaining budget
            # strictly below the internal 0.6s natural-exit wait cap upon EOF so remaining-budget
            # exhaustion is exercised deterministically without fragile wall-clock tuning.
            dir_short = td_path / "short"
            dir_short.mkdir()
            fake_short, _cfg_short, log_short = _make_fake_codex(
                dir_short,
                {
                    "reject_config_fields": ["features.goals"],
                    "early_eof_delay_sec": 0.0 if os.name == "nt" else 4.0,
                },
            )
            env_short = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_short)}
            cfg_short = Config(
                refiner=RefinerConfig(provider="codex-cli", max_retries=0, timeout_sec=5.0)
            )
            import agent_voice_input.refiner_codex_cli as _codex_mod

            real_monotonic = time.monotonic
            virtual_now: list[float | None] = [None]

            def _shifted_monotonic() -> float:
                if virtual_now[0] is not None:
                    return virtual_now[0]
                return real_monotonic()

            class _ShiftedTime:
                def __init__(self) -> None:
                    self.monotonic = _shifted_monotonic

                def __getattr__(self, name: str) -> object:
                    return getattr(time, name)

            shifted_time = _ShiftedTime()
            ref_short = CodexCliRefiner(
                cfg_short,
                env=env_short,
                runtime_dir=td_path / "rt-short",
                clock_fn=shifted_time.monotonic,
            )
            eff_dl_box = [0.0]
            eof_shifted = [False]
            in_natural_wait = [False]
            natural_wait_timeouts: list[float] = []
            orig_run_sess = ref_short._run_app_server_session
            orig_spawn = ref_short._spawn_worker
            orig_discard = ref_short._discard_worker

            def _spy_run_sess(*args: object, **kwargs: object) -> object:
                dl = kwargs.get("deadline")
                if dl is not None:
                    eff_dl_box[0] = float(dl)  # type: ignore[arg-type]
                else:
                    eff_dl_box[0] = shifted_time.monotonic() + float(kwargs["timeout_sec"])  # type: ignore[arg-type]
                return orig_run_sess(*args, **kwargs)  # type: ignore[arg-type]

            def _spy_spawn(*args: object, **kwargs: object) -> _CodexCliWorker:
                w = orig_spawn(*args, **kwargs)  # type: ignore[arg-type]
                orig_proc_wait = w.proc.wait
                orig_proc_poll = w.proc.poll
                saved_rc: list[int | None] = [None]

                def _spy_proc_poll() -> int | None:
                    if os.name == "nt" and in_natural_wait[0]:
                        return None
                    return orig_proc_poll()

                def _spy_proc_wait(timeout: float | None = None) -> int:
                    if in_natural_wait[0] and timeout is not None:
                        step = float(timeout)
                        if step <= 0.0:
                            raise AssertionError(
                                f"natural-exit wait requested non-positive timeout: {step!r}"
                            )
                        natural_wait_timeouts.append(step)
                        assert virtual_now[0] is not None
                        virtual_now[0] += step
                        raise subprocess.TimeoutExpired(w.proc.args, step)
                    if os.name == "nt" and not eof_shifted[0] and timeout == 0.3:
                        # Windows venvlauncher.exe keeps stdout open until child exit, so
                        # simulate pre-exit EOF timeout deterministically to exercise the
                        # exact same natural-exit short-budget loop.
                        orig_proc_wait(timeout=timeout)
                        saved_rc[0] = w.proc.returncode
                        w.proc.returncode = None
                        now_real = real_monotonic()
                        virtual_now[0] = max(now_real, eff_dl_box[0] - 0.18)
                        eof_shifted[0] = True
                        in_natural_wait[0] = True
                        raise subprocess.TimeoutExpired(w.proc.args, 0.3)
                    try:
                        return orig_proc_wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        if not eof_shifted[0] and timeout == 0.3:
                            now_real = real_monotonic()
                            virtual_now[0] = max(now_real, eff_dl_box[0] - 0.18)
                            eof_shifted[0] = True
                            in_natural_wait[0] = True
                        raise

                w.proc.wait = _spy_proc_wait  # type: ignore[method-assign]
                w.proc.poll = _spy_proc_poll  # type: ignore[method-assign]
                w._saved_win_rc = saved_rc  # type: ignore[attr-defined]
                return w

            def _spy_discard(*args: object, **kwargs: object) -> None:
                in_natural_wait[0] = False
                if os.name == "nt" and args:
                    fw = args[0]
                    saved_rc = getattr(fw, "_saved_win_rc", None)
                    if isinstance(saved_rc, list) and saved_rc and saved_rc[0] is not None:
                        fw.proc.returncode = saved_rc[0]  # type: ignore[attr-defined]
                orig_discard(*args, **kwargs)  # type: ignore[arg-type]

            try:
                with (
                    mock.patch.object(_codex_mod, "time", shifted_time),
                    mock.patch.object(ref_short, "_run_app_server_session", side_effect=_spy_run_sess),
                    mock.patch.object(ref_short, "_spawn_worker", side_effect=_spy_spawn),
                    mock.patch.object(ref_short, "_discard_worker", side_effect=_spy_discard),
                ):
                    res_short = ref_short.refine("short budget draft", session_key="sess-short")
                self.assertTrue(eof_shifted[0], "expected EOF initial wait to trigger short-budget shift")
                self.assertTrue(natural_wait_timeouts, "expected natural-exit wait loop to execute")
                total_natural_wait = sum(natural_wait_timeouts)
                self.assertGreater(
                    total_natural_wait,
                    0.10,
                    f"natural-exit wait should consume remaining ~0.18s budget, got {natural_wait_timeouts!r}",
                )
                self.assertLess(
                    total_natural_wait,
                    0.25,
                    f"natural-exit wait should be bounded by remaining ~0.18s budget (<0.6s), got {natural_wait_timeouts!r}",
                )
                self.assertAlmostEqual(
                    total_natural_wait,
                    0.18,
                    places=4,
                    msg=f"natural-exit virtual wait should match 0.18s remaining budget, got {natural_wait_timeouts!r}",
                )
                self.assertEqual(res_short.used_fallback, "asr_draft")
                self.assertEqual(len([e for e in _read_log(log_short) if e["event"] == "spawn"]), 1)
                self.assertEqual(ref_short._get_pruned_disabled_features(str(fake_short)), frozenset())
            finally:
                in_natural_wait[0] = False
                ref_short.close()

            # 3. Cancellation arriving during worker.stop() cleanup must raise cancelled and never cache.
            dir_cancel = td_path / "cancel"
            dir_cancel.mkdir()
            fake_cancel, _cfg_cancel, log_cancel = _make_fake_codex(
                dir_cancel,
                {"reject_config_fields": ["features.goals"]},
            )
            env_cancel = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_cancel)}
            cfg_cancel = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref_cancel = CodexCliRefiner(cfg_cancel, env=env_cancel, runtime_dir=td_path / "rt-cancel")
            token = CancelToken()
            orig_stop = _CodexCliWorker.stop

            def _stop_and_cancel(worker_self: _CodexCliWorker, *, fast: bool = False) -> None:
                orig_stop(worker_self, fast=fast)
                token.cancel("user_cancel")

            try:
                with mock.patch.object(_CodexCliWorker, "stop", autospec=True, side_effect=_stop_and_cancel):
                    res_cancel = ref_cancel.refine(
                        "cleanup cancel draft",
                        session_key="sess-cancel",
                        cancel_token=token,
                    )
                self.assertEqual(res_cancel.used_fallback, "user_cancel")
                self.assertEqual(len([e for e in _read_log(log_cancel) if e["event"] == "spawn"]), 1)
                self.assertEqual(ref_cancel._get_pruned_disabled_features(str(fake_cancel)), frozenset())
            finally:
                ref_cancel.close()

    def test_post_init_exit_never_prunes_and_cache_isolated_per_codex_bin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            dir_post = td_path / "post_init"
            dir_post.mkdir()
            fake_post, _cfg_p, log_p = _make_fake_codex(
                dir_post,
                {
                    "post_init_exit_stderr": (
                        "Error: unknown configuration field `features.goals` for -c/--config."
                    )
                },
            )
            env_post = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_post)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref_post = CodexCliRefiner(cfg, env=env_post, runtime_dir=td_path / "rt-post")
            try:
                res = ref_post.refine("post init draft", session_key="sess-post")
                self.assertEqual(res.used_fallback, "asr_draft")
                spawns = [e for e in _read_log(log_p) if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 1)
                self.assertEqual(ref_post._get_pruned_disabled_features(str(fake_post)), frozenset())
            finally:
                ref_post.close()

            # Distinct codex_bin paths keep isolated pruned-feature caches on the same refiner instance.
            dir_a = td_path / "bin_a"
            dir_b = td_path / "bin_b"
            dir_a.mkdir()
            dir_b.mkdir()
            fake_a, _cfg_a, log_a = _make_fake_codex(
                dir_a,
                {"reject_config_fields": ["features.goals"]},
            )
            fake_b, _cfg_b, log_b = _make_fake_codex(dir_b, {})
            shared_env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_a)}
            ref_iso = CodexCliRefiner(cfg, env=shared_env, runtime_dir=td_path / "rt-iso")
            try:
                with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING"):
                    res_a = ref_iso.refine("draft a", session_key="sess-a")
                self.assertEqual(res_a.used_fallback, "")
                self.assertEqual(ref_iso._get_pruned_disabled_features(str(fake_a)), frozenset({"goals"}))
                self.assertEqual(ref_iso._get_pruned_disabled_features(str(fake_b)), frozenset())

                shared_env["CODEX_BIN"] = str(fake_b)
                res_b = ref_iso.refine("draft b", session_key="sess-b")
                self.assertEqual(res_b.used_fallback, "")
                spawns_a = [e for e in _read_log(log_a) if e["event"] == "spawn"]
                spawns_b = [e for e in _read_log(log_b) if e["event"] == "spawn"]
                self.assertEqual(len(spawns_a), 2)
                self.assertEqual(len(spawns_b), 1)
                self.assertIn("features.goals=false", spawns_b[0]["argv"])
            finally:
                ref_iso.close()

    def test_unknown_optional_features_auto_pruned_cached_and_warned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {"reject_config_fields": ["features.goals", "features.tool_suggest"]},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING") as cm:
                    res1 = ref.refine("first draft", session_key="sess-prune")
                self.assertEqual(res1.used_fallback, "")
                self.assertEqual(res1.text, "Cleaned reply 1.")
                warn_text = "\n".join(cm.output)
                self.assertIn("features.goals", warn_text)
                self.assertIn("features.tool_suggest", warn_text)

                spawns_after_first = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns_after_first), 3)
                for ev in spawns_after_first:
                    self.assertNotIn("features.pets=false", ev["argv"])
                    for req in _CODEX_REQUIRED_CONFIG_OVERRIDES:
                        self.assertIn(req, ev["argv"])
                self.assertIn("features.goals=false", spawns_after_first[0]["argv"])
                self.assertNotIn("features.goals=false", spawns_after_first[1]["argv"])
                self.assertIn("features.tool_suggest=false", spawns_after_first[1]["argv"])
                self.assertNotIn("features.goals=false", spawns_after_first[2]["argv"])
                self.assertNotIn("features.tool_suggest=false", spawns_after_first[2]["argv"])

                # Evict worker and run again: cached pruned set avoids re-hitting rejected flags.
                self.assertEqual(ref.evict_connections(), 1)
                res2 = ref.refine("second draft", session_key="sess-prune-2")
                self.assertEqual(res2.used_fallback, "")
                spawns_after_second = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns_after_second), 4)
                self.assertNotIn("features.goals=false", spawns_after_second[3]["argv"])
                self.assertNotIn("features.tool_suggest=false", spawns_after_second[3]["argv"])
            finally:
                ref.close()

    def test_unknown_required_config_key_fails_closed_without_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {"reject_config_fields": ["model_provider"]},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("hello draft", session_key="sess-req")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("model_provider", res.warning)
                rt = ref.runtime_status()
                self.assertIsNotNone(rt)
                assert rt is not None
                self.assertFalse(rt.ready)
                self.assertEqual(rt.state, "error")
                self.assertEqual(rt.status_category, "config_error")
                spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 1)

                status, _ms_val, detail = ref.probe_ping(timeout_sec=5.0)
                self.assertEqual(status, "FAIL")
                self.assertIn("model_provider", detail)
                spawns2 = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns2), 2)
            finally:
                ref.close()

    def test_bounded_retry_fails_closed_if_pruned_feature_repeats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {"always_reject_config_field": "features.goals"},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING"):
                    res = ref.refine("bounded draft", session_key="sess-bound")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("features.goals", res.warning)
                spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                # Spawn 1 passes features.goals=false -> prunes; Spawn 2 omits it -> still rejected -> fail-closed!
                self.assertEqual(len(spawns), 2)
                self.assertIn("features.goals=false", spawns[0]["argv"])
                self.assertNotIn("features.goals=false", spawns[1]["argv"])
            finally:
                ref.close()

    def test_mixed_required_and_optional_rejection_fails_closed_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "reject_stderr_lines": [
                        "Error: unknown configuration field `features.goals` for -c/--config.",
                        "Error: unknown configuration field `notify` for -c/--config.",
                    ]
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("mixed draft", session_key="sess-mixed")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("notify", res.warning)
                spawns = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns), 1)
            finally:
                ref.close()

    def test_probe_ping_non_reusable_prunes_optional_feature_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "reject_config_fields": ["features.goals"],
                    "reject_config_no_backticks": True,
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli"))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING"):
                    status1, _ms1, detail1 = ref.probe_ping(timeout_sec=5.0)
                self.assertEqual(status1, "OK", detail1)
                spawns1 = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns1), 2)

                status2, _ms2, detail2 = ref.probe_ping(timeout_sec=5.0)
                self.assertEqual(status2, "OK", detail2)
                spawns2 = [e for e in _read_log(log_path) if e["event"] == "spawn"]
                self.assertEqual(len(spawns2), 3)
                self.assertNotIn("features.goals=false", spawns2[2]["argv"])
            finally:
                ref.close()


class CodexCliPolicyZeroRetryTests(unittest.TestCase):
    def test_turn_failed_policy_block_zero_retry_discards_worker_and_preserves_ready_status(self) -> None:
        for case_name, err_obj in (
            (
                "http_400_content_policy",
                {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                    "message": "content_policy_violation: blocked by safety system",
                },
            ),
            (
                "invalid_prompt_message",
                {
                    "codexErrorInfo": {"other": {}},
                    "message": "invalid_prompt: rejected as a result of our safety system",
                },
            ),
        ):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, log_path = _make_fake_codex(
                    td_path,
                    {
                        "turn_behavior_by_turn": {"1": "turn_failed_custom", "2": "ok"},
                        "turn_failed_error": err_obj,
                        "reply_text": "Clean second turn.",
                    },
                )
                env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
                ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
                try:
                    res1 = ref.refine("first turn draft", session_key="sess-pol")
                    self.assertEqual(res1.used_fallback, "asr_draft")
                    self.assertIn("codex-cli blocked by policy", res1.warning)
                    self.assertIsNone(ref._worker)
                    st = ref.runtime_status()
                    self.assertNotEqual(st.state, "config_error")
                    self.assertNotEqual(st.status_category, "config_error")

                    entries1 = _read_log(log_path)
                    self.assertEqual(len([e for e in entries1 if e["event"] == "spawn"]), 1)
                    self.assertEqual(
                        len([e for e in entries1 if e["event"] == "rpc" and e["method"] == "turn/start"]),
                        1,
                    )

                    # Next turn MUST spawn a fresh worker and start a new thread (NEVER resume blocked thread)
                    res2 = ref.refine("second turn draft", session_key="sess-pol")
                    self.assertEqual(res2.used_fallback, "")
                    self.assertEqual(res2.text, "Clean second turn.")
                    entries2 = _read_log(log_path)
                    self.assertEqual(len([e for e in entries2 if e["event"] == "spawn"]), 2)
                    rpc_methods = [e["method"] for e in entries2 if e["event"] == "rpc"]
                    self.assertEqual(rpc_methods.count("thread/start"), 2)
                    self.assertEqual(rpc_methods.count("thread/resume"), 0)
                finally:
                    ref.close()

    def test_turn_start_rpc_policy_error_zero_retry_discards_worker_and_not_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "turn_behavior_by_turn": {"1": "turn_start_rpc_error", "2": "ok"},
                    "turn_start_rpc_error": {
                        "code": -32600,
                        "message": "HTTP 400: Your request was rejected as a result of our safety system.",
                        "data": {"httpStatusCode": 400, "code": "content_policy_violation"},
                    },
                    "reply_text": "Recovered cleanly.",
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res1 = ref.refine("rpc policy draft", session_key="sess-rpc-pol")
                self.assertEqual(res1.used_fallback, "asr_draft")
                self.assertIn("codex-cli blocked by policy", res1.warning)
                self.assertIsNone(ref._worker)
                self.assertNotEqual(ref.runtime_status().state, "config_error")
                self.assertNotEqual(ref.runtime_status().status_category, "config_error")
                entries1 = _read_log(log_path)
                self.assertEqual(
                    len([e for e in entries1 if e["event"] == "rpc" and e["method"] == "turn/start"]),
                    1,
                )

                res2 = ref.refine("next draft", session_key="sess-rpc-pol")
                self.assertEqual(res2.used_fallback, "")
                self.assertEqual(res2.text, "Recovered cleanly.")
                entries2 = _read_log(log_path)
                self.assertEqual(len([e for e in entries2 if e["event"] == "spawn"]), 2)
                self.assertEqual(
                    [e["method"] for e in entries2 if e["event"] == "rpc"].count("thread/resume"),
                    0,
                )
            finally:
                ref.close()

    def test_phase_refusal_zero_retry_discards_worker_and_allows_refusal_with_final_answer(self) -> None:
        for refusal_text in ("I cannot assist with that.", None):
            with self.subTest(refusal_text=refusal_text), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, log_path = _make_fake_codex(
                    td_path,
                    {
                        "turn_behavior_by_turn": {"1": "phase_refusal_only", "2": "ok"},
                        "refusal_text": refusal_text,
                        "reply_text": "Fresh session reply.",
                    },
                )
                env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
                ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
                try:
                    res1 = ref.refine("refusal turn", session_key="sess-ref")
                    self.assertEqual(res1.used_fallback, "asr_draft")
                    self.assertIn("codex-cli refused the turn", res1.warning)
                    self.assertIsNone(ref._worker)
                    self.assertNotEqual(ref.runtime_status().state, "config_error")
                    self.assertNotEqual(ref.runtime_status().status_category, "config_error")
                    entries1 = _read_log(log_path)
                    self.assertEqual(
                        len([e for e in entries1 if e["event"] == "rpc" and e["method"] == "turn/start"]),
                        1,
                    )

                    res2 = ref.refine("after refusal", session_key="sess-ref")
                    self.assertEqual(res2.used_fallback, "")
                    self.assertEqual(res2.text, "Fresh session reply.")
                    entries2 = _read_log(log_path)
                    self.assertEqual(len([e for e in entries2 if e["event"] == "spawn"]), 2)
                    self.assertEqual(
                        [e["method"] for e in entries2 if e["event"] == "rpc"].count("thread/resume"),
                        0,
                    )
                finally:
                    ref.close()

        # Contrast: refusal item accompanied by a valid final_answer still succeeds
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {"turn_behavior": "phase_refusal_and_final"},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("mixed phases", session_key="sess-ref-ok")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Valid final output.")
            finally:
                ref.close()

    def test_structured_code_unshadowed_error_notif_refusal_eof_and_completed_items(self) -> None:
        # 1) RPC error with codexErrorInfo="other" + data.code="content_policy_violation" -> 0 retry policy
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "turn_behavior_by_turn": {"1": "turn_start_rpc_error", "2": "ok"},
                    "turn_start_rpc_error": {
                        "code": -32000,
                        "message": "Request failed",
                        "data": {"codexErrorInfo": "other", "code": "content_policy_violation"},
                    },
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("unshadowed rpc", session_key="sess-unshadow-rpc")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("codex-cli blocked by policy", res.warning)
                self.assertIsNone(ref._worker)
                self.assertEqual(
                    len([e for e in _read_log(log_path) if e["event"] == "rpc" and e["method"] == "turn/start"]),
                    1,
                )
            finally:
                ref.close()

        # 2) turn/failed with codexErrorInfo="other" + error.code="content_policy_violation" -> 0 retry policy
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "turn_behavior_by_turn": {"1": "turn_failed_custom", "2": "ok"},
                    "turn_failed_error": {
                        "codexErrorInfo": "other",
                        "code": "content_policy_violation",
                        "message": "Request failed",
                    },
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
            try:
                res = ref.refine("unshadowed turn failed", session_key="sess-unshadow-tf")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("codex-cli blocked by policy", res.warning)
                self.assertIsNone(ref._worker)
                self.assertEqual(
                    len([e for e in _read_log(log_path) if e["event"] == "rpc" and e["method"] == "turn/start"]),
                    1,
                )
            finally:
                ref.close()

        # 3) method="error" notification, phase="refusal" + EOF, and turn/completed.items refusal -> 0 retry policy
        for beh, exp_warn in (
            ("error_notif_policy", "codex-cli blocked by policy"),
            ("phase_refusal_then_eof", "codex-cli refused the turn"),
            ("completed_items_refusal_only", "codex-cli refused the turn"),
        ):
            with self.subTest(behavior=beh), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, log_path = _make_fake_codex(
                    td_path,
                    {"turn_behavior_by_turn": {"1": beh, "2": "ok"}},
                )
                env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
                ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
                try:
                    res = ref.refine(f"draft {beh}", session_key=f"sess-{beh}")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertIn(exp_warn, res.warning)
                    self.assertIsNone(ref._worker)
                    self.assertEqual(
                        len([e for e in _read_log(log_path) if e["event"] == "rpc" and e["method"] == "turn/start"]),
                        1,
                    )
                finally:
                    ref.close()

        # 4) additionalDetails serialized JSON error object or string with structured policy code -> 0 retry policy;
        #    non-policy JSON parameter error stays non-policy; malformed '{' text preserves fallback matching.
        from agent_voice_input.refiner_codex_cli import _codex_error_from_turn_failed

        for case_name, err_payload in (
            ("obj_content_filter", {"error": {"code": "content_filter", "message": "Request denied"}}),
            ("str_content_policy_violation", {"error": "content_policy_violation"}),
            ("str_content_filter", {"error": "content_filter"}),
        ):
            with self.subTest(serialized_details=case_name), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, log_path = _make_fake_codex(
                    td_path,
                    {
                        "turn_behavior_by_turn": {"1": "turn_failed_custom", "2": "ok"},
                        "turn_failed_error": {
                            "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                            "message": "unexpected status 400 Bad Request",
                            "additionalDetails": json.dumps(err_payload),
                        },
                    },
                )
                env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2))
                ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
                try:
                    res = ref.refine("serialized details draft", session_key=f"sess-ser-{case_name}")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertIn("codex-cli blocked by policy", res.warning)
                    self.assertIsNone(ref._worker)
                    self.assertEqual(
                        len([e for e in _read_log(log_path) if e["event"] == "rpc" and e["method"] == "turn/start"]),
                        1,
                    )
                finally:
                    ref.close()

        str_phrase_err = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                    "message": "unexpected status 400 Bad Request",
                    "additionalDetails": json.dumps({"error": "Request blocked by safety system"}),
                }
            }
        )
        self.assertEqual(str_phrase_err.source, "policy")

        for neg_name, neg_payload in (
            (
                "obj_unknown_param",
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": "Unknown parameter: content_filter",
                    }
                },
            ),
            ("str_unknown_param", {"error": "Unknown parameter: content_filter"}),
            ("str_non_policy_code", {"error": "invalid_request_error"}),
        ):
            with self.subTest(serialized_details_neg=neg_name):
                neg_err = _codex_error_from_turn_failed(
                    {
                        "error": {
                            "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                            "message": "unexpected status 400 Bad Request",
                            "additionalDetails": json.dumps(neg_payload),
                        }
                    }
                )
                self.assertNotEqual(neg_err.source, "policy")

        raw_brace_err = _codex_error_from_turn_failed(
            {
                "error": {
                    "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 400}},
                    "message": "unexpected status 400 Bad Request",
                    "additionalDetails": "{malformed json content_policy_violation",
                }
            }
        )
        self.assertEqual(raw_brace_err.source, "policy")


class CodexCliSlowTurnForensicsTests(unittest.TestCase):
    def _wrap_spawn_with_event_clock(
        self,
        ref: CodexCliRefiner,
        clock_box: list[float],
        on_event: object,
        *,
        expected_min_stderr: int = 0,
        expected_pre_turn_stderr: int = 0,
    ) -> object:
        orig_spawn = ref._spawn_worker

        def _wrapped(*, codex_bin: str, empty_dir: Path) -> _CodexCliWorker:
            w = orig_spawn(codex_bin=codex_bin, empty_dir=empty_dir)
            orig_get = w.events.get

            def _timed_get(block: bool = True, timeout: float | None = None):
                ev = orig_get(block=block, timeout=timeout)
                ev_type, payload = ev
                if ev_type == "stdout" and isinstance(payload, str):
                    line = payload.strip()
                    if line.startswith("{"):
                        try:
                            msg = json.loads(line)
                        except ValueError:
                            msg = None
                        if isinstance(msg, dict):
                            if (
                                expected_pre_turn_stderr > 0
                                and "id" in msg
                                and isinstance(msg.get("result"), dict)
                                and "thread" in msg["result"]
                            ):
                                dl = time.monotonic() + 2.0
                                while time.monotonic() < dl and w.stderr_line_count() < expected_pre_turn_stderr:
                                    time.sleep(0.005)
                            if (
                                expected_min_stderr > 0
                                and msg.get("method") == "turn/completed"
                            ):
                                dl = time.monotonic() + 2.0
                                while time.monotonic() < dl and w.stderr_line_count() < expected_min_stderr:
                                    time.sleep(0.005)
                            on_event(msg, clock_box)  # type: ignore[operator]
                return ev

            w.events.get = _timed_get  # type: ignore[method-assign]
            return w

        return _wrapped

    def test_fast_clean_turn_emits_zero_codex_turn_logs(self) -> None:
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(td_path, {"reply_text": "Quick ok."})
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock[0])
            try:
                with self.assertNoLogs("agent_voice_input.refiner_codex_cli", level="INFO"):
                    res = ref.refine("quick draft", session_key="sess-fast")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Quick ok.")
            finally:
                ref.close()

    def test_slow_success_logs_info_with_4_segments_pre_rpc_first_event_stderr_delta_and_zero_privacy(self) -> None:
        secret_key = "sk-proj-" + ("9" * 28)
        secret_method = "vendor/superSecretInternalMethod"
        secret_stderr = f"SENSITIVE_STDERR_PROSE {secret_key}"
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Slow ok.",
                    "handshake_stderr_lines": [f"hs_{i}" for i in range(5)],
                    "turn_stderr_repeat_count": 260,
                    "turn_stderr_repeat_line": secret_stderr,
                    "pre_turn_start_notifs": [
                        {"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": "__TID__", "turnId": "__TURN_ID__"}},
                        {"jsonrpc": "2.0", "method": "account/rateLimits/updated", "params": {"tier": "plus"}},
                        {"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "__TID__", "turnId": "__TURN_ID__", "item": {"id": "u0", "type": "userMessage"}}},
                        {"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "__TID__", "turnId": "__TURN_ID__", "item": {"id": "r0", "type": "reasoning"}}},
                    ],
                    "turn_extra_notifs": [
                        {"jsonrpc": "2.0", "method": secret_method, "params": {"threadId": "__TID__", "turnId": "__TURN_ID__", "detail": secret_key}},
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", fast=True, include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock[0])

            def _on_event(msg: dict[str, object], clk: list[float]) -> None:
                m = msg.get("method")
                if m == "turn/started":
                    clk[0] += 0.010
                elif m == "account/rateLimits/updated":
                    clk[0] += 0.015
                elif m == "item/started" and (msg.get("params") or {}).get("item", {}).get("id") == "u0":  # type: ignore[union-attr]
                    clk[0] += 0.015
                elif m == "item/started" and (msg.get("params") or {}).get("item", {}).get("id") == "r0":  # type: ignore[union-attr]
                    clk[0] += 0.020
                elif "id" in msg and isinstance(msg.get("result"), dict) and "turn" in msg["result"]:  # type: ignore[operator]
                    clk[0] += 0.060
                elif m == secret_method:
                    clk[0] += 16.000
                elif m == "item/completed":
                    clk[0] += 0.100
                elif m == "turn/completed":
                    clk[0] += 0.030

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(
                            ref,
                            clock,
                            _on_event,
                            expected_pre_turn_stderr=5,
                            expected_min_stderr=265,
                        ),
                    ),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm,
                ):
                    res = ref.refine("slow draft", session_key="sess-slow-ok", allow_fast=True)
                self.assertEqual(res.used_fallback, "")
                self.assertTrue(res.used_fast)
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm.output)
                line = turn_logs[0]
                self.assertTrue(line.startswith("INFO:agent_voice_input.refiner_codex_cli:codex_turn:"), line)
                self.assertIn("stage=refine outcome=ok model=gpt-6.1-terra fast=1 reused_worker=0 cold_thread=1", line)
                self.assertIn("idle_s=0.0", line)
                self.assertIn("start_rpc_ms=120 first_event_ms=60 max_gap_ms=16060 turn_ms=16250", line)
                self.assertIn("in_tok=1200 cached_tok=0 out_tok=24", line)
                self.assertIn("err_n=0 will_retry_n=0 other_notifs_n=2 stderr_delta=260", line)
                # Strict zero-privacy assertions
                self.assertNotIn(secret_key, line)
                self.assertNotIn(secret_method, line)
                self.assertNotIn("SENSITIVE_STDERR_PROSE", line)
                self.assertNotIn("thr-", line)
                self.assertNotIn("turn-", line)
            finally:
                ref.close()

    def test_fast_turn_with_error_notifs_logs_warning_and_counts_will_retry_zero_privacy(self) -> None:
        err_secret = "ERR_MSG_SPOKEN_PROSE_SECRET_SENTINEL"
        clock = [2000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Recovered.",
                    "turn_extra_notifs": [
                        {
                            "jsonrpc": "2.0",
                            "method": "error",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "willRetry": True,
                                "error": {"message": f"reconnecting {err_secret}"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "error",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "willRetry": False,
                                "error": {"message": f"minor warn {err_secret}"},
                            },
                        },
                        # Other thread error MUST be ignored
                        {
                            "jsonrpc": "2.0",
                            "method": "error",
                            "params": {
                                "threadId": "thr-other",
                                "turnId": "turn-other",
                                "willRetry": True,
                                "error": {"message": "ignored other thread"},
                            },
                        },
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock[0])
            try:
                with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING") as cm:
                    res = ref.refine("error notif draft", session_key="sess-err-notif")
                self.assertEqual(res.used_fallback, "")
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm.output)
                line = turn_logs[0]
                self.assertTrue(line.startswith("WARNING:agent_voice_input.refiner_codex_cli:codex_turn:"), line)
                self.assertIn("outcome=ok", line)
                self.assertIn("err_n=2 will_retry_n=1 other_notifs_n=0", line)
                self.assertNotIn(err_secret, line)
            finally:
                ref.close()

    def test_slow_failure_logs_warning_with_dash_milestones_and_slow_cancel_logs_nothing(self) -> None:
        # 1. Slow failure (turn/start returns RPC error after 16s -> start_rpc_ms='-', first_event_ms='-', in_tok='-')
        clock_fail = [3000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "turn_behavior": "turn_start_rpc_error",
                    "turn_start_rpc_error": {"code": -32000, "message": "upstream failure"},
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0, include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_fail[0])

            def _on_fail_event(msg: dict[str, object], clk: list[float]) -> None:
                if "id" in msg and "error" in msg:
                    clk[0] += 16.500

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(ref, clock_fail, _on_fail_event),
                    ),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING") as cm_fail,
                ):
                    res_fail = ref.refine("slow fail draft", session_key="sess-slow-fail")
                self.assertEqual(res_fail.used_fallback, "asr_draft")
                self.assertIsNone(ref._worker)  # Worker discard invariant intact
                turn_logs = [ln for ln in cm_fail.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm_fail.output)
                line = turn_logs[0]
                self.assertIn("outcome=status", line)
                self.assertIn("start_rpc_ms=- first_event_ms=- max_gap_ms=16500 turn_ms=16500", line)
                self.assertIn("in_tok=- cached_tok=- out_tok=-", line)
            finally:
                ref.close()

        # 2. User cancel on slow turn MUST emit ZERO codex_turn logs
        clock_cancel = [4000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {"turn_behavior": "slow_interruptible"},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0, include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_cancel[0])
            tok = CancelToken()

            def _on_cancel_event(msg: dict[str, object], clk: list[float]) -> None:
                if "id" in msg and isinstance(msg.get("result"), dict) and "turn" in msg["result"]:  # type: ignore[operator]
                    clk[0] += 18.0
                    tok.cancel("cancelled")

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(ref, clock_cancel, _on_cancel_event),
                    ),
                    self.assertNoLogs("agent_voice_input.refiner_codex_cli", level="INFO"),
                ):
                    res_c = ref.refine("cancel slow draft", session_key="sess-cancel-slow", cancel_token=tok)
                self.assertEqual(res_c.used_fallback, "cancelled")
            finally:
                ref.close()

    def test_slow_single_hop_audio_logs_stage_audio_info(self) -> None:
        clock_a = [5000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Audio slow ok.",
                    "models_pages": [
                        {
                            "data": [
                                {
                                    "id": "gpt-6.3-astra",
                                    "model": "gpt-6.3-astra",
                                    "hidden": False,
                                    "inputModalities": ["text", "audio"],
                                    "defaultReasoningEffort": "low",
                                    "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                                }
                            ],
                            "nextCursor": None,
                        }
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", fast=True, include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_a[0])

            def _on_audio_event(msg: dict[str, object], clk: list[float]) -> None:
                if msg.get("method") == "turn/completed":
                    clk[0] += 15.200

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(ref, clock_a, _on_audio_event),
                    ),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm_a,
                ):
                    asr_res = ref.transcribe_audio("data:audio/wav;base64,AAAA", allow_fast=True)
                self.assertEqual(asr_res.text, "Audio slow ok.")
                self.assertTrue(asr_res.used_fast)
                turn_logs = [ln for ln in cm_a.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm_a.output)
                self.assertIn("stage=audio outcome=ok model=gpt-6.3-astra fast=1", turn_logs[0])
                self.assertIn("turn_ms=15200", turn_logs[0])
            finally:
                ref.close()

    def test_pre_turn_start_policy_notif_then_eof_or_rpc_error_zero_retries_and_scope_isolation(self) -> None:
        # 1. Pre-turn/start-response policy error notification + EOF / RPC error / normal response -> 0 retries,
        #    worker discarded, outcome=policy, err_n=1.
        for beh in ("eof_before_turn_start_resp", "rpc_error_before_turn_start_resp", "ok"):
            with self.subTest(behavior=beh), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, log_path = _make_fake_codex(
                    td_path,
                    {
                        "turn_behavior_by_turn": {"1": beh, "2": "ok"},
                        "turn_start_rpc_error": {"code": -32000, "message": "generic rpc fail"},
                        "pre_turn_start_notifs": [
                            {
                                "jsonrpc": "2.0",
                                "method": "turn/started",
                                "params": {"threadId": "__TID__", "turnId": "__TURN_ID__"},
                            },
                            {
                                "jsonrpc": "2.0",
                                "method": "error",
                                "params": {
                                    "threadId": "__TID__",
                                    "turnId": "__TURN_ID__",
                                    "willRetry": False,
                                    "error": {
                                        "codexErrorInfo": "other",
                                        "code": "content_policy_violation",
                                        "message": "blocked",
                                    },
                                },
                            },
                            {
                                "jsonrpc": "2.0",
                                "method": "custom/preNotice",
                                "params": {"threadId": "__TID__", "turnId": "__TURN_ID__"},
                            },
                        ],
                    },
                )
                env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2, include_git_status=False))
                ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
                try:
                    with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING") as cm:
                        res = ref.refine("policy pre-notif draft", session_key=f"sess-pre-pol-{beh}")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertEqual(res.retries, 0)
                    self.assertIn("codex-cli blocked by policy", res.warning)
                    self.assertIsNone(ref._worker)
                    turn_starts = [
                        e for e in _read_log(log_path) if e["event"] == "rpc" and e["method"] == "turn/start"
                    ]
                    self.assertEqual(len(turn_starts), 1)
                    turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                    self.assertEqual(len(turn_logs), 1, cm.output)
                    self.assertIn("outcome=policy", turn_logs[0])
                    self.assertIn("err_n=1 will_retry_n=0", turn_logs[0])
                    if beh != "ok":
                        self.assertIn("other_notifs_n=1", turn_logs[0])
                finally:
                    ref.close()

        # 2. Scope isolation: other threadId / other turnId (once turn/started establishes turnId)
        #    MUST NOT trigger policy block or increment err_n; non-policy error before EOF retries and logs err_n=1.
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Recovered after foreign pre-notif.",
                    "turn_behavior_by_turn": {"1": "eof_before_turn_start_resp", "2": "ok"},
                    "pre_turn_start_notifs": [
                        {
                            "jsonrpc": "2.0",
                            "method": "turn/started",
                            "params": {"threadId": "__TID__", "turnId": "__TURN_ID__"},
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "error",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "turn-stale-999",
                                "willRetry": False,
                                "error": {"code": "content_policy_violation", "message": "stale turn"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "error",
                            "params": {
                                "threadId": "thr-other-999",
                                "turnId": "__TURN_ID__",
                                "willRetry": False,
                                "error": {"code": "content_policy_violation", "message": "other thread"},
                            },
                        },
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=1, include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", sleep_fn=lambda _s: None)
            try:
                res = ref.refine("foreign scope draft", session_key="sess-foreign-pre")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Recovered after foreign pre-notif.")
                self.assertEqual(res.retries, 1)
                turn_starts = [
                    e for e in _read_log(log_path) if e["event"] == "rpc" and e["method"] == "turn/start"
                ]
                self.assertEqual(len(turn_starts), 2)
            finally:
                ref.close()

        # 3. Pre-turn/start non-policy error (willRetry=True) + EOF -> transient retry succeeds AND
        #    attempt 1 codex_turn logs err_n=1 will_retry_n=1.
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Retried ok.",
                    "turn_behavior_by_turn": {"1": "eof_before_turn_start_resp", "2": "ok"},
                    "pre_turn_start_notifs": [
                        {
                            "jsonrpc": "2.0",
                            "method": "error",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "willRetry": True,
                                "error": {"message": "transient upstream disconnect"},
                            },
                        },
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=1, include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", sleep_fn=lambda _s: None)
            try:
                with self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING") as cm:
                    res = ref.refine("transient pre-err", session_key="sess-pre-transient")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.retries, 1)
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 2, cm.output)  # Both attempts had the buffered error notif
                self.assertIn("outcome=no_result", turn_logs[0])
                self.assertIn("err_n=1 will_retry_n=1", turn_logs[0])
            finally:
                ref.close()

        # 4. Pre-turn/start item/completed refusal or failed policy turn/completed + EOF -> 0 retries policy
        for name, pre_notif in (
            (
                "item_refusal",
                {
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {
                        "threadId": "__TID__",
                        "turnId": "__TURN_ID__",
                        "item": {"id": "a1", "type": "agentMessage", "phase": "refusal", "text": ""},
                    },
                },
            ),
            (
                "completed_failed_policy",
                {
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {
                        "threadId": "__TID__",
                        "turn": {
                            "id": "__TURN_ID__",
                            "status": "failed",
                            "items": [],
                            "error": {"code": "content_policy_violation", "message": "denied"},
                        },
                    },
                },
            ),
        ):
            with self.subTest(pre_refusal=name), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_bin, _cfg_path, log_path = _make_fake_codex(
                    td_path,
                    {
                        "turn_behavior_by_turn": {"1": "eof_before_turn_start_resp", "2": "ok"},
                        "pre_turn_start_notifs": [pre_notif],
                    },
                )
                env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=2, include_git_status=False))
                ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt")
                try:
                    res = ref.refine("pre refusal", session_key=f"sess-{name}")
                    self.assertEqual(res.used_fallback, "asr_draft")
                    self.assertEqual(res.retries, 0)
                    self.assertIsNone(ref._worker)
                    turn_starts = [
                        e for e in _read_log(log_path) if e["event"] == "rpc" and e["method"] == "turn/start"
                    ]
                    self.assertEqual(len(turn_starts), 1)
                finally:
                    ref.close()

    def test_turn_completed_freezes_end_time_and_stderr_before_unsubscribe(self) -> None:
        # 1. Stateless request (session_key="", triggers _try_unsubscribe) finishing at 14.8s + 400ms
        #    unsubscribe MUST NOT cross the 15s slow-turn threshold.
        clock_148 = [6000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Done at 14.8s.",
                    "unsubscribe_stderr_lines": ["unsub_1", "unsub_2", "unsub_3"],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_148[0])

            def _on_ev_148(msg: dict[str, object], clk: list[float]) -> None:
                if msg.get("method") == "turn/completed":
                    clk[0] += 14.800
                elif "id" in msg and isinstance(msg.get("result"), dict) and msg["result"].get("status") == "unsubscribed":  # type: ignore[union-attr]
                    clk[0] += 0.400

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(ref, clock_148, _on_ev_148),
                    ),
                    self.assertNoLogs("agent_voice_input.refiner_codex_cli", level="INFO"),
                ):
                    res = ref.refine("under threshold draft", session_key="")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Done at 14.8s.")
            finally:
                ref.close()

        # 2. Slow turn at 15.2s + 400ms unsubscribe (with 4 cleanup stderr lines) MUST freeze turn_ms=15200
        #    and exclude cleanup stderr_delta & tail_gap.
        clock_152 = [6100.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Done at 15.2s.",
                    "turn_stderr_lines": ["t_err_1", "t_err_2"],
                    "unsubscribe_stderr_lines": ["u_err_1", "u_err_2", "u_err_3", "u_err_4"],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_152[0])

            def _on_ev_152(msg: dict[str, object], clk: list[float]) -> None:
                if msg.get("method") == "item/completed":
                    clk[0] += 15.000
                elif msg.get("method") == "turn/completed":
                    clk[0] += 0.200
                elif "id" in msg and isinstance(msg.get("result"), dict) and msg["result"].get("status") == "unsubscribed":  # type: ignore[union-attr]
                    clk[0] += 0.400

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(
                            ref, clock_152, _on_ev_152, expected_min_stderr=2
                        ),
                    ),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm,
                ):
                    res = ref.refine("slow unsub draft", session_key="")
                self.assertEqual(res.used_fallback, "")
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm.output)
                self.assertIn("max_gap_ms=15000 turn_ms=15200", turn_logs[0])
                self.assertIn("stderr_delta=2", turn_logs[0])
            finally:
                ref.close()

        # 3. Buffered early turn/completed arriving at 14.8s before a late 15.3s turn/start response
        #    freezes completion at 14.8s and does NOT misclassify as >= 15s slow turn.
        clock_early = [6200.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Ignored extra.",
                    "pre_turn_start_notifs": [
                        {
                            "jsonrpc": "2.0",
                            "method": "item/completed",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "item": {"id": "early1", "type": "agentMessage", "text": "Early ok."},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "turn/completed",
                            "params": {
                                "threadId": "__TID__",
                                "turn": {"id": "__TURN_ID__", "status": "completed", "items": []},
                            },
                        },
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_early[0])

            def _on_early(msg: dict[str, object], clk: list[float]) -> None:
                if msg.get("method") == "turn/completed":
                    clk[0] += 14.800
                elif "id" in msg and isinstance(msg.get("result"), dict) and "turn" in msg["result"]:  # type: ignore[operator]
                    clk[0] += 0.500

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(ref, clock_early, _on_early),
                    ),
                    self.assertNoLogs("agent_voice_input.refiner_codex_cli", level="INFO"),
                ):
                    res = ref.refine("early completed", session_key="sess-early-done")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Early ok.")
            finally:
                ref.close()

    def test_slow_turn_model_field_uses_strict_safe_token_and_redacts_free_text_and_secrets(self) -> None:
        # 1. Implicit model + model/rerouted with multi-word sentinel -> codex_turn logs model=other
        clock_r = [7000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Rerouted ok.",
                    "turn_extra_notifs": [
                        {
                            "jsonrpc": "2.0",
                            "method": "model/rerouted",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "fromModel": "gpt-6.1-terra",
                                "toModel": "SYNTHETIC LOG SENTINEL",
                            },
                        },
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", model="", include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_r[0])

            def _on_r(msg: dict[str, object], clk: list[float]) -> None:
                if msg.get("method") == "turn/completed":
                    clk[0] += 15.500

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(ref, clock_r, _on_r),
                    ),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm,
                ):
                    res = ref.refine("reroute sentinel", session_key="sess-reroute-sentinel")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.model, "SYNTHETIC LOG SENTINEL")
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm.output)
                self.assertIn("model=other", turn_logs[0])
                self.assertNotIn("SYNTHETIC", turn_logs[0])
                self.assertNotIn("SENTINEL", turn_logs[0])
            finally:
                ref.close()

        # 2. Implicit model + thread/start returning free-text model or secret-like token -> model=other
        secret_tok = "sk-proj-" + ("z" * 24)
        for bad_model, forbidden_sub in (
            ("FREE TEXT THREAD MODEL", "FREE"),
            (secret_tok, secret_tok),
        ):
            with self.subTest(bad_model=bad_model), tempfile.TemporaryDirectory() as td:
                clock_t = [7100.0]
                td_path = Path(td)
                fake_bin, _cfg_path, _log_path = _make_fake_codex(
                    td_path,
                    {
                        "reply_text": "Thread model ok.",
                        "thread_start_model": bad_model,
                    },
                )
                env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin), "OPENAI_API_KEY": secret_tok}
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", model="", include_git_status=False))
                ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_t[0])

                def _on_t(msg: dict[str, object], clk: list[float]) -> None:
                    if msg.get("method") == "turn/completed":
                        clk[0] += 15.500

                try:
                    with (
                        mock.patch.object(
                            ref,
                            "_spawn_worker",
                            side_effect=self._wrap_spawn_with_event_clock(ref, clock_t, _on_t),
                        ),
                        self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm,
                    ):
                        res = ref.refine("thread model sentinel", session_key="sess-ts-sentinel")
                    self.assertEqual(res.used_fallback, "")
                    turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                    self.assertEqual(len(turn_logs), 1, cm.output)
                    self.assertIn("model=other", turn_logs[0])
                    self.assertNotIn(forbidden_sub, turn_logs[0])
                finally:
                    ref.close()

    def test_first_event_ms_excludes_user_message_echo_and_global_notifs_without_thread_id(self) -> None:
        clock_fe = [8000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Upstream arrived late.",
                    "turn_extra_notifs": [
                        {
                            "jsonrpc": "2.0",
                            "method": "account/rateLimits/updated",
                            "params": {"tier": "plus"},
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "item/started",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "item": {"id": "u_extra", "type": "userMessage"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "item/completed",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "item": {"id": "u_extra", "type": "userMessage"},
                            },
                        },
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_fe[0])

            def _on_fe(msg: dict[str, object], clk: list[float]) -> None:
                m = msg.get("method")
                item_obj = (msg.get("params") or {}).get("item") or {}  # type: ignore[union-attr]
                item_id = item_obj.get("id")
                item_type = item_obj.get("type")
                if m == "account/rateLimits/updated":
                    clk[0] += 0.020
                elif m == "item/started" and item_id == "u_extra" and item_type == "userMessage":
                    clk[0] += 0.030
                elif m == "item/completed" and item_id == "u_extra" and item_type == "userMessage":
                    clk[0] += 0.050
                elif m == "thread/tokenUsage/updated":
                    clk[0] += 15.900
                elif m == "turn/completed":
                    clk[0] += 0.050

            try:
                with (
                    mock.patch.object(
                        ref,
                        "_spawn_worker",
                        side_effect=self._wrap_spawn_with_event_clock(ref, clock_fe, _on_fe),
                    ),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm,
                ):
                    res = ref.refine("late upstream", session_key="sess-fe-filter")
                self.assertEqual(res.used_fallback, "")
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm.output)
                # Total before first real thread-scoped non-userMessage event (thread/tokenUsage/updated)
                # = 20 + 30 + 50 + 15900 = 16000ms (userMessage echoes & global notif without threadId excluded)
                self.assertIn("first_event_ms=16000 max_gap_ms=15900 turn_ms=16050", turn_logs[0])
            finally:
                ref.close()

    def test_reused_worker_slow_turn_logs_reused_worker_and_idle_s(self) -> None:
        clock_rw = [9000.0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {"reply_text": "Warm worker ok."},
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", include_git_status=False))
            ref = CodexCliRefiner(
                cfg,
                env=env,
                runtime_dir=td_path / "rt",
                clock_fn=lambda: clock_rw[0],
                wall_clock_fn=lambda: clock_rw[0],
            )
            turn_n = [0]

            def _on_rw(msg: dict[str, object], clk: list[float]) -> None:
                if msg.get("method") == "turn/completed":
                    turn_n[0] += 1
                    if turn_n[0] == 2:
                        clk[0] += 15.500

            try:
                with mock.patch.object(
                    ref,
                    "_spawn_worker",
                    side_effect=self._wrap_spawn_with_event_clock(ref, clock_rw, _on_rw),
                ):
                    r1 = ref.refine("first warm-up turn", session_key="sess-reused-slow")
                    self.assertEqual(r1.used_fallback, "")
                    # Advance clock 42.3s (well within 3600s idle TTL) before second turn on same worker/thread
                    clock_rw[0] += 42.3
                    with self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm:
                        r2 = ref.refine("second reused slow turn", session_key="sess-reused-slow")
                self.assertEqual(r2.used_fallback, "")
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm.output)
                self.assertIn("reused_worker=1 cold_thread=0 idle_s=42.3 sess_init_ms=0", turn_logs[0])
                self.assertIn("turn_ms=15500", turn_logs[0])
            finally:
                ref.close()

    def test_buffered_turn_completed_freezes_metrics_on_start_error_and_ignores_trailing_notifs(self) -> None:
        # 1. _drain_buffered_notifs_on_turn_start_error freezes turn_completed_ts & stderr_count
        #    and skips trailing buffered notifications after turn/completed so max_gap_ms/turn_ms/stderr_delta stay exact.
        clock_err = [9100.0]
        stderr_err = [0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "turn_behavior_by_turn": {"1": "rpc_error_before_turn_start_resp"},
                    "pre_turn_start_notifs": [
                        {
                            "jsonrpc": "2.0",
                            "method": "error",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "willRetry": True,
                                "error": {"message": "upstream blip"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "turn/completed",
                            "params": {
                                "threadId": "__TID__",
                                "turn": {"id": "__TURN_ID__", "status": "completed", "items": []},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "custom/trailingAfterCompleted",
                            "params": {"threadId": "__TID__", "turnId": "__TURN_ID__"},
                        },
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=0, include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_err[0])

            def _on_err_ev(msg: dict[str, object], clk: list[float]) -> None:
                m = msg.get("method")
                if m == "error":
                    clk[0] += 1.000
                    stderr_err[0] = 1
                elif m == "turn/completed":
                    clk[0] += 13.800
                    stderr_err[0] = 2
                elif m == "custom/trailingAfterCompleted":
                    clk[0] += 20.000
                    stderr_err[0] = 7
                elif "id" in msg and "error" in msg:
                    clk[0] += 5.000
                    stderr_err[0] = 9

            base_spawn_err = self._wrap_spawn_with_event_clock(ref, clock_err, _on_err_ev)

            def _spawn_err(*, codex_bin: str, empty_dir: Path) -> _CodexCliWorker:
                w = base_spawn_err(codex_bin=codex_bin, empty_dir=empty_dir)  # type: ignore[operator]
                w.stderr_line_count = lambda: stderr_err[0]  # type: ignore[method-assign]
                return w

            try:
                with (
                    mock.patch.object(ref, "_spawn_worker", side_effect=_spawn_err),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="WARNING") as cm,
                ):
                    res = ref.refine("start error freeze", session_key="sess-err-freeze")
                self.assertEqual(res.used_fallback, "asr_draft")
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm.output)
                self.assertIn("first_event_ms=1000 max_gap_ms=13800 turn_ms=14800", turn_logs[0])
                self.assertIn("err_n=1 will_retry_n=1 other_notifs_n=1 stderr_delta=2", turn_logs[0])
            finally:
                ref.close()

        # 2. Normal buffered replay with trailing notification after turn/completed MUST NOT inflate max_gap_ms.
        clock_ok = [9200.0]
        stderr_ok = [0]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin, _cfg_path, _log_path = _make_fake_codex(
                td_path,
                {
                    "reply_text": "Ignored extra.",
                    "pre_turn_start_notifs": [
                        {
                            "jsonrpc": "2.0",
                            "method": "item/completed",
                            "params": {
                                "threadId": "__TID__",
                                "turnId": "__TURN_ID__",
                                "item": {"id": "buf1", "type": "agentMessage", "text": "Buffered ok."},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "turn/completed",
                            "params": {
                                "threadId": "__TID__",
                                "turn": {"id": "__TURN_ID__", "status": "completed", "items": []},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "custom/trailingAfterCompleted",
                            "params": {"threadId": "__TID__", "turnId": "__TURN_ID__"},
                        },
                    ],
                },
            )
            env = {"HOME": str(td_path), "PATH": "", "CODEX_BIN": str(fake_bin)}
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", include_git_status=False))
            ref = CodexCliRefiner(cfg, env=env, runtime_dir=td_path / "rt", clock_fn=lambda: clock_ok[0])

            def _on_ok_ev(msg: dict[str, object], clk: list[float]) -> None:
                m = msg.get("method")
                if m == "item/completed":
                    clk[0] += 1.000
                    stderr_ok[0] = 1
                elif m == "turn/completed":
                    clk[0] += 14.200
                    stderr_ok[0] = 2
                elif m == "custom/trailingAfterCompleted":
                    clk[0] += 20.000
                    stderr_ok[0] = 8
                elif "id" in msg and isinstance(msg.get("result"), dict) and "turn" in msg["result"]:  # type: ignore[operator]
                    clk[0] += 1.000
                    stderr_ok[0] = 9

            base_spawn_ok = self._wrap_spawn_with_event_clock(ref, clock_ok, _on_ok_ev)

            def _spawn_ok(*, codex_bin: str, empty_dir: Path) -> _CodexCliWorker:
                w = base_spawn_ok(codex_bin=codex_bin, empty_dir=empty_dir)  # type: ignore[operator]
                w.stderr_line_count = lambda: stderr_ok[0]  # type: ignore[method-assign]
                return w

            try:
                with (
                    mock.patch.object(ref, "_spawn_worker", side_effect=_spawn_ok),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm,
                ):
                    res = ref.refine("normal trailing freeze", session_key="sess-ok-freeze")
                self.assertEqual(res.used_fallback, "")
                self.assertEqual(res.text, "Buffered ok.")
                turn_logs = [ln for ln in cm.output if "codex_turn:" in ln]
                self.assertEqual(len(turn_logs), 1, cm.output)
                self.assertIn("first_event_ms=1000 max_gap_ms=14200 turn_ms=15200", turn_logs[0])
                self.assertIn("other_notifs_n=1 stderr_delta=2", turn_logs[0])
            finally:
                ref.close()


if __name__ == "__main__":
    unittest.main()
