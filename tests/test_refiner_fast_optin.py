"""Offline unit tests for opt-in turn-scoped [refiner].fast and Pro-tier startup tip."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import json
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import wave

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input import cli_common as cli_common_mod  # noqa: E402
from agent_voice_input import local_cli  # noqa: E402
from agent_voice_input import cli_ping as cli_ping_mod
from agent_voice_input import cli_run as cli_run_mod
from agent_voice_input.config import (
    Config,
    ConfigError,
    GeneralHistoryConfig,
    ProviderCredentials,
    RefinerConfig,
    _validate_config,
    compute_config_signature,
    explain_pipeline_selection,
    is_openai_official_url,
    load_config,
)
from agent_voice_input.control_ipc import describe_daemon_drift
from agent_voice_input.daemon import VoiceInputDaemon
from agent_voice_input.http_transport import HttpRequest, HttpResponse
from agent_voice_input.llm_common import AsrResult
from agent_voice_input.openai_oauth import AccessTokenResult
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome
from agent_voice_input.refiner import create_refiner
from agent_voice_input.refiner_codex_cli import (
    CodexCliRefiner,
    CodexRuntimeStatus,
    _codex_normalize_plan_type,
    _codex_parse_account,
)
from agent_voice_input.refiner_core import _is_strict_official_openai_responses_url
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner


def _python_child_base_env(base_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build hermetic child env safe for Python subprocesses on POSIX and Windows (PATH='')."""
    env: dict[str, str] = {}
    if _os_compat.is_windows():
        for k in (
            "SYSTEMROOT",
            "WINDIR",
            "SYSTEMDRIVE",
            "COMSPEC",
            "TEMP",
            "TMP",
            "PATHEXT",
            "PROGRAMDATA",
            "NUMBER_OF_PROCESSORS",
        ):
            val = os.environ.get(k)
            if val is not None:
                env[k] = val
        local_app = base_dir / "localappdata"
        app_data = base_dir / "appdata"
        local_app.mkdir(parents=True, exist_ok=True)
        app_data.mkdir(parents=True, exist_ok=True)
        env["USERPROFILE"] = str(base_dir)
        env["LOCALAPPDATA"] = str(local_app)
        env["APPDATA"] = str(app_data)
    env["HOME"] = str(base_dir)
    env["PATH"] = ""
    if extra:
        env.update(extra)
    return env


@contextlib.contextmanager
def _fake_codex_cli_env(
    base_dir: Path,
    *,
    plan_type: str = "prolite",
    reply_text: str = "Refined output.",
    login_mode: str = "chatgpt",
    extra_env: dict[str, str] | None = None,
):
    """Create a cross-platform hermetic fake ``codex`` executable passing real BatBadBut validation.

    On POSIX, emits an executable shebang script directly.
    On Windows, emits a real local ``codex.exe`` target so ``validate_local_cli_refiner_config`` and
    real ``local_cli.resolve_local_cli_command`` BatBadBut checks execute unmocked, then delegates
    only that verified stub's argv to ``[sys.executable, "-I", "-X", "utf8", fake_codex.py]``.
    """
    cfg_path = base_dir / "fake_codex_cfg.json"
    log_path = base_dir / "fake_codex_log.jsonl"
    cfg_path.write_text(
        json.dumps({"plan_type": plan_type, "reply_text": reply_text, "login_mode": login_mode}),
        encoding="utf-8",
    )
    script_body = f"""import json, sys, pathlib

cfg_path = pathlib.Path({str(cfg_path)!r})
log_path = pathlib.Path({str(log_path)!r})

def load_cfg():
    return json.loads(cfg_path.read_text(encoding="utf-8"))

def log(ev):
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

argv = sys.argv[1:]
cfg = load_cfg()
if argv[:2] == ["login", "status"]:
    mode = cfg.get("login_mode", "chatgpt")
    if mode == "chatgpt":
        sys.stdout.write("Logged in using ChatGPT\\n")
        sys.exit(0)
    sys.stdout.write("Not logged in\\n")
    sys.exit(1)

if argv and argv[0] == "app-server":
    log({{"event": "spawn", "argv": argv}})
    thread_seq = 0
    turn_seq = 0
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {{}}
        log({{"event": "rpc", "method": method, "params": params}})
        cfg = load_cfg()
        if method == "initialize":
            emit({{"jsonrpc": "2.0", "id": rid, "result": {{"serverInfo": {{"name": "fake-codex"}}}}}})
        elif method == "initialized":
            continue
        elif method == "account/read":
            acct = {{"type": "chatgpt", "email": "hidden@example.test"}}
            if "plan_type" in cfg and cfg["plan_type"] is not None:
                acct["planType"] = cfg["plan_type"]
            emit({{"jsonrpc": "2.0", "id": rid, "result": {{
                "account": acct,
                "userId": cfg.get("user_id", "user-fast-test"),
            }}}})
        elif method == "config/read":
            emit({{"jsonrpc": "2.0", "id": rid, "result": {{"config": {{"model_provider": "openai"}}, "layers": []}}}})
        elif method == "model/list":
            emit({{"jsonrpc": "2.0", "id": rid, "result": {{"data": [{{
                "id": "gpt-6.1-terra",
                "model": "gpt-6.1-terra",
                "defaultReasoningEffort": "low",
                "supportedReasoningEfforts": ["low", "medium"],
                "inputModalities": ["text"],
            }}]}}}})
        elif method == "thread/start":
            thread_seq += 1
            tid = f"thr-{{thread_seq}}"
            emit({{"jsonrpc": "2.0", "id": rid, "result": {{"thread": {{"id": tid}}, "model": "gpt-6.1-terra", "modelProvider": "openai"}}}})
        elif method == "thread/unsubscribe":
            emit({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
        elif method == "turn/start":
            if cfg.get("turn_error"):
                emit({{"jsonrpc": "2.0", "id": rid, "error": cfg["turn_error"]}})
                continue
            turn_seq += 1
            tid = params.get("threadId", "thr-1")
            turn_id = f"turn-{{turn_seq}}"
            emit({{"jsonrpc": "2.0", "id": rid, "result": {{"turn": {{"id": turn_id}}}}}})
            emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{
                "threadId": tid,
                "turnId": turn_id,
                "item": {{"type": "agentMessage", "phase": "final_answer", "text": cfg.get("reply_text", "Refined.")}},
            }}}})
            emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{
                "threadId": tid,
                "turn": {{"id": turn_id, "status": "completed", "items": []}},
            }}}})
    sys.exit(0)
sys.exit(2)
"""
    if _os_compat.is_windows():
        script_path = base_dir / "fake_codex.py"
        script_path.write_text(script_body, encoding="utf-8")
        bin_path = base_dir / "codex.exe"
        bin_path.write_bytes(b"MZ-fake-codex-stub")
        abs_bin = os.path.abspath(str(bin_path))
        real_resolve = local_cli.resolve_local_cli_command

        def _win_resolve_wrapper(target: str, *args, **kwargs) -> list[str]:
            argv = real_resolve(target, *args, **kwargs)
            if len(argv) == 1 and os.path.normcase(argv[0]) == os.path.normcase(abs_bin):
                return [sys.executable, "-I", "-X", "utf8", str(script_path)]
            return argv

        env = _python_child_base_env(base_dir, {"CODEX_BIN": str(bin_path), **(extra_env or {})})
        with mock.patch.object(local_cli, "resolve_local_cli_command", side_effect=_win_resolve_wrapper):
            yield bin_path, cfg_path, log_path, env
    else:
        bin_path = base_dir / "fake-codex"
        bin_path.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
        bin_path.chmod(stat.S_IRWXU)
        env = _python_child_base_env(base_dir, {"CODEX_BIN": str(bin_path), **(extra_env or {})})
        yield bin_path, cfg_path, log_path, env


def _write_test_wav(path: Path) -> Path:
    """Write a short non-silent 16kHz mono 16-bit PCM WAV file (0.5s) for selftest_wav."""
    samples = [4000 if (i % 2 == 0) else -4000 for i in range(8000)]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class _MinimalStubPlatform:
    def start_recording(self, *_a, **_kw):
        return None

    def stop_recording(self, *_a, **_kw):
        return b""

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow(hwnd=101, process="Notes", title="Notes", bundle_id="com.apple.Notes")

    def deliver_text(self, text: str, **_kw) -> PasteOutcome:
        return PasteOutcome(True, False, "pasted", "")

    def close(self, *_a, **_kw):
        return None


class _MinimalStubAsr:
    provider_name = "dashscope"

    def transcribe(self, *_a, **_kw):
        return AsrResult(text="hello", provider="dashscope", model="qwen3-asr-flash", latency_ms=10)


class TestRefinerFastConfig(unittest.TestCase):
    def test_fast_defaults_false_and_strict_bool_validation(self) -> None:
        self.assertFalse(RefinerConfig().fast)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "config.toml"
            cfg_path.write_text("[refiner]\nprovider = \"codex-cli\"\n", encoding="utf-8")
            cfg, _ = load_config(config_path=cfg_path, env={"HOME": str(td_path)}, load_default_env_files=False)
            self.assertFalse(cfg.refiner.fast)

            for bad_raw in ('fast = "true"', 'fast = "false"', "fast = 1", "fast = 0", "fast = []"):
                with self.subTest(bad_raw=bad_raw):
                    cfg_path.write_text(f"[refiner]\nprovider = \"codex-cli\"\n{bad_raw}\n", encoding="utf-8")
                    with self.assertRaises((ConfigError, ValueError)):
                        load_config(
                            config_path=cfg_path,
                            env={"HOME": str(td_path)},
                            load_default_env_files=False,
                        )

        # Direct programmatic non-bool assignment is also rejected by _validate_config
        bad_cfg = Config(refiner=RefinerConfig(provider="codex-cli"))
        bad_cfg.refiner.fast = "true"  # type: ignore[assignment]
        with self.assertRaises(ConfigError):
            _validate_config(bad_cfg)

    def test_refiner_config_field_order_and_programmatic_non_bool_never_enables_fast(self) -> None:
        # m3: fast MUST sit after general_history so legacy positional args stay aligned
        init_fields = [f.name for f in dataclasses.fields(RefinerConfig) if f.init]
        self.assertLess(init_fields.index("general_history"), init_fields.index("fast"))
        gh_custom = GeneralHistoryConfig(enabled=False)
        pos_cfg = RefinerConfig(
            "codex-cli",
            "gpt-6.1-terra",
            "auto",
            "low",
            (),
            True,
            200000,
            "auto",
            "",
            "",
            0,
            90.0,
            2,
            False,
            gh_custom,
        )
        self.assertIs(pos_cfg.general_history, gh_custom)
        self.assertIs(pos_cfg.fast, False)

        # m3: programmatic non-bool values ("false", "true", 1) MUST NEVER enable Fast
        captured: list[dict[str, object]] = []

        def _tx(req: HttpRequest) -> HttpResponse:
            captured.append(json.loads(req.body.decode("utf-8")))
            ev = {
                "type": "response.completed",
                "response": {
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "Ok."}]}],
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
            }
            return HttpResponse(
                status=200,
                headers={"content-type": "text/event-stream"},
                body=f"event: response.completed\ndata: {json.dumps(ev)}\n\n".encode("utf-8"),
            )

        for bad_val in ("false", "true", 1, [True]):
            with self.subTest(bad_val=bad_val):
                bad_oai_cfg = Config(refiner=RefinerConfig(provider="openai", fast=bad_val, max_retries=0))  # type: ignore[arg-type]
                pipe = explain_pipeline_selection(
                    bad_oai_cfg, env={"OPENAI_API_KEY": "sk-oai-test"}, oauth_status={}, codex_cli_status={}
                )
                self.assertIs(pipe["refiner"]["fast"], False)

                ref_oai = create_refiner(bad_oai_cfg, env={"OPENAI_API_KEY": "sk-oai-test"}, transport=_tx)
                self.assertIsInstance(ref_oai, OpenAIResponsesRefiner)
                assert isinstance(ref_oai, OpenAIResponsesRefiner)
                try:
                    self.assertIs(ref_oai.fast, False)
                    res = ref_oai.refine("draft")
                    self.assertEqual(res.used_fallback, "")
                    self.assertNotIn("service_tier", captured[-1])
                    payload_direct = ref_oai._build_payload(
                        model="gpt-6.1-terra",
                        effort="low",
                        instructions="sys",
                        context_blocks=(),
                        final_block="usr",
                        session_uuid="",
                        url="https://api.openai.com/v1/responses",
                        fast=bad_val,  # type: ignore[arg-type]
                    )
                    self.assertNotIn("service_tier", payload_direct)
                finally:
                    ref_oai.close()

                ref_oai_direct = OpenAIResponsesRefiner(
                    Config(refiner=RefinerConfig(provider="openai")),
                    env={"OPENAI_API_KEY": "sk-oai-test"},
                    fast=bad_val,  # type: ignore[arg-type]
                    transport=_tx,
                )
                try:
                    self.assertIs(ref_oai_direct.fast, False)
                finally:
                    ref_oai_direct.close()

                bad_codex_cfg = Config(refiner=RefinerConfig(provider="codex-cli", fast=bad_val))  # type: ignore[arg-type]
                ref_codex_direct = CodexCliRefiner(bad_codex_cfg, env={"HOME": "/nonexistent", "PATH": ""})
                try:
                    self.assertIs(ref_codex_direct.fast, False)
                finally:
                    ref_codex_direct.close()
                ref_codex_kw = CodexCliRefiner(
                    Config(refiner=RefinerConfig(provider="codex-cli")),
                    env={"HOME": "/nonexistent", "PATH": ""},
                    fast=bad_val,  # type: ignore[arg-type]
                )
                try:
                    self.assertIs(ref_codex_kw.fast, False)
                finally:
                    ref_codex_kw.close()

    def test_strict_official_openai_url_validation_rejects_malformed_urls(self) -> None:
        # M2: unified strict official endpoint validation (config + request time)
        valid_base_urls = (
            "",
            "   ",
            "https://api.openai.com/v1",
            "https://api.openai.com/v1/",
            "https://api.openai.com:443/v1",
            "https://API.OPENAI.COM:443/v1/",
            "https://api.openai.com./v1",
            "https://api.openai.com/v1/responses",
            "https://api.openai.com/v1/responses/",
            "https://api.openai.com:443/v1/responses",
        )
        for ok_url in valid_base_urls:
            with self.subTest(ok_url=ok_url):
                self.assertTrue(is_openai_official_url(ok_url))
                expected_resp = ok_url.strip().lower().rstrip("/").endswith("/v1/responses")
                self.assertEqual(_is_strict_official_openai_responses_url(ok_url), expected_resp)

        malformed_urls = (
            "https://api.openai.com:/v1",
            "https://api.openai.com:/v1/responses",
            "https://api.openai.com../v1",
            "https://api.openai.com../v1/responses",
            "https://api.openai.com /v1",
            "https:// api.openai.com/v1",
            "https://api.ope\tnai.com/v1",
            "https://api.openai.com/v1\n",
            "https://api.openai.com/v1\r",
            "https://api.openai.com/v1/responses\t",
            "https://\uff41\uff50\uff49.openai.com/v1",
            "https://\uff41\uff50\uff49.openai.com/v1/responses",
            "https://api.openai.com/v1?",
            "https://api.openai.com/v1#",
            "https://api.openai.com/v1/responses?",
            "https://api.openai.com/v1/responses#",
            "https://api.openai.com/v1//",
            "https://api.openai.com/V1",
            "https://api.openai.com/v1/Responses",
            "\t",
        )
        ref_oai_on = OpenAIResponsesRefiner(
            Config(refiner=RefinerConfig(provider="openai", fast=True)),
            env={"OPENAI_API_KEY": "sk-oai-test"},
        )
        try:
            for bad_url in malformed_urls:
                with self.subTest(bad_url=bad_url):
                    self.assertFalse(is_openai_official_url(bad_url))
                    self.assertFalse(_is_strict_official_openai_responses_url(bad_url))
                    bad_cfg = Config(refiner=RefinerConfig(provider="openai", base_url=bad_url, fast=True))
                    with self.assertRaises(ConfigError):
                        _validate_config(bad_cfg)
                    payload = ref_oai_on._build_payload(
                        model="gpt-6.1-terra",
                        effort="low",
                        instructions="sys",
                        context_blocks=(),
                        final_block="usr",
                        session_uuid="sess-1",
                        url=bad_url,
                    )
                    self.assertNotIn("service_tier", payload)
                    self.assertNotIn("prompt_cache_key", payload)
        finally:
            ref_oai_on.close()

        # M2 (r2): real load_config() (TOML & JSON) preserves control chars / fullwidth spaces for strict rejection
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            control_or_fw_urls = (
                "https://api.openai.com/v1\n",
                "https://api.openai.com/v1\t",
                "https://api.openai.com/v1\r",
                "\thttps://api.openai.com/v1",
                "\u3000https://api.openai.com/v1",
                "https://api.openai.com/v1\u3000",
                "\t",
                "\u3000",
            )
            for prov in ("openai", "auto"):
                # Plain ASCII spaces around official URL remain valid through load_config()
                ok_toml = td_path / f"ok_{prov}.toml"
                ok_toml.write_text(
                    f'[refiner]\nprovider = "{prov}"\nbase_url = "  https://api.openai.com/v1  "\nfast = true\n',
                    encoding="utf-8",
                )
                cfg_ok, _ = load_config(
                    config_path=ok_toml,
                    env={"HOME": str(td_path)},
                    load_default_env_files=False,
                )
                self.assertEqual(cfg_ok.refiner.base_url, "https://api.openai.com/v1")
                self.assertTrue(cfg_ok.refiner.fast)

                for bad_url in control_or_fw_urls:
                    with self.subTest(fmt="toml", provider=prov, bad_url=bad_url):
                        toml_path = td_path / "bad_url.toml"
                        toml_path.write_text(
                            f'[refiner]\nprovider = "{prov}"\nbase_url = {json.dumps(bad_url, ensure_ascii=False)}\nfast = true\n',
                            encoding="utf-8",
                        )
                        with self.assertRaises(ConfigError):
                            load_config(
                                config_path=toml_path,
                                env={"HOME": str(td_path)},
                                load_default_env_files=False,
                            )
                    with self.subTest(fmt="json", provider=prov, bad_url=bad_url):
                        json_path = td_path / "bad_url.json"
                        json_path.write_text(
                            json.dumps(
                                {
                                    "refiner": {
                                        "provider": prov,
                                        "base_url": bad_url,
                                        "fast": True,
                                    }
                                },
                                ensure_ascii=False,
                            ),
                            encoding="utf-8",
                        )
                        with self.assertRaises(ConfigError):
                            load_config(
                                config_path=json_path,
                                env={"HOME": str(td_path)},
                                load_default_env_files=False,
                            )

    def test_fast_provider_compatibility_allowlist_and_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "config.toml"

            allowed_tomls = [
                '[refiner]\nprovider = "codex-cli"\nfast = true\n',
                '[refiner]\nprovider = "chatgpt"\nfast = true\n',
                '[refiner]\nprovider = "codex"\nfast = true\n',
                '[refiner]\nprovider = "openai"\nfast = true\n',
                '[refiner]\nprovider = "openai"\napi = "responses"\nbase_url = "https://api.openai.com/v1"\nfast = true\n',
                '[refiner]\nprovider = "auto"\nfast = true\n',
                '[refiner]\nprovider = "auto"\nbase_url = "https://api.openai.com/v1"\nfast = true\n',
            ]
            for toml_txt in allowed_tomls:
                with self.subTest(allowed=toml_txt.strip()):
                    cfg_path.write_text(toml_txt, encoding="utf-8")
                    cfg, _ = load_config(
                        config_path=cfg_path,
                        env={"HOME": str(td_path)},
                        load_default_env_files=False,
                    )
                    self.assertTrue(cfg.refiner.fast)

            rejected_tomls = [
                '[refiner]\nprovider = "agy"\nfast = true\n',
                '[refiner]\nprovider = "gemini"\nfast = true\n',
                '[refiner]\nprovider = "openrouter"\nfast = true\n',
                '[refiner]\nprovider = "deepseek"\nfast = true\n',
                '[refiner]\nprovider = "dashscope"\nfast = true\n',
                '[refiner]\nprovider = "volcengine"\nfast = true\n',
                '[refiner]\nprovider = "groq"\nfast = true\n',
                '[refiner]\nprovider = "siliconflow"\nfast = true\n',
                '[refiner]\nprovider = "off"\nfast = true\n',
                '[refiner]\nprovider = "openai-compatible"\nbase_url = "https://proxy.example.com/v1"\nmodel = "m"\nfast = true\n',
                '[refiner]\nprovider = "openai"\nbase_url = "https://proxy.example.com/v1"\nfast = true\n',
                '[refiner]\nprovider = "openai"\napi = "chat-completions"\nfast = true\n',
                '[refiner]\nprovider = "auto"\napi = "chat-completions"\nfast = true\n',
                '[refiner]\nprovider = "auto"\nbase_url = "https://proxy.example.com/v1"\nmodel = "m"\nfast = true\n',
                '[refiner]\nprovider = "auto"\nbase_url = "https://openrouter.ai/api/v1"\nfast = true\n',
            ]
            for toml_txt in rejected_tomls:
                with self.subTest(rejected=toml_txt.strip()):
                    cfg_path.write_text(toml_txt, encoding="utf-8")
                    with self.assertRaises((ConfigError, ValueError)):
                        load_config(
                            config_path=cfg_path,
                            env={"HOME": str(td_path)},
                            load_default_env_files=False,
                        )

        self.assertFalse(RefinerConfig(provider="off", fast=True).supports_fast(""))
        self.assertFalse(RefinerConfig(provider="off", fast=True).supports_fast("false"))
        self.assertTrue(RefinerConfig(provider="auto", fast=True).supports_fast("codex-cli"))
        self.assertTrue(RefinerConfig(provider="auto", fast=True).supports_fast("chatgpt"))
        self.assertTrue(RefinerConfig(provider="auto", fast=True).supports_fast("openai"))
        self.assertFalse(RefinerConfig(provider="auto", fast=True).supports_fast("openrouter"))

    def test_explain_pipeline_and_config_drift_reflect_fast_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "config.toml"
            cfg_path.write_text('[refiner]\nprovider = "auto"\nfast = false\n', encoding="utf-8")
            env = {"HOME": str(td_path), "OPENROUTER_API_KEY": "sk-or-test-key"}
            sig_off = compute_config_signature(cfg_path, env)

            cfg_on = Config(refiner=RefinerConfig(provider="auto", fast=True))
            # Resolved to openrouter under auto -> fast must be False
            pipe_or = explain_pipeline_selection(
                cfg_on,
                env=env,
                oauth_status={},
                codex_cli_status={"state": "missing_cli"},
            )
            self.assertEqual(pipe_or["refiner"]["provider"], "openrouter")
            self.assertFalse(pipe_or["refiner"]["fast"])

            # Resolved to codex-cli under auto -> fast must be True
            pipe_codex = explain_pipeline_selection(
                cfg_on,
                env=env,
                oauth_status={},
                codex_cli_status={"state": "chatgpt", "bin": "/usr/local/bin/codex"},
            )
            self.assertEqual(pipe_codex["refiner"]["provider"], "codex-cli")
            self.assertTrue(pipe_codex["refiner"]["fast"])

            # Toggling fast = true in config.toml triggers config_drift
            cfg_path.write_text('[refiner]\nprovider = "auto"\nfast = true\n', encoding="utf-8")
            st = os.stat(cfg_path)
            os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            sig_on = compute_config_signature(cfg_path, env)
            self.assertNotEqual(sig_off, sig_on)
            drift = describe_daemon_drift(
                {"config_sig": sig_off, "config_path": str(cfg_path.resolve())},
                current_config_sig=sig_on,
                current_config_path=str(cfg_path.resolve()),
            )
            self.assertTrue(drift["config_drift"])


class TestCodexCliFastAndPlanType(unittest.TestCase):
    def test_normalize_plan_type_and_parse_account_sanitization(self) -> None:
        self.assertEqual(_codex_normalize_plan_type("ProLite"), "prolite")
        self.assertEqual(_codex_normalize_plan_type("  PROMAX "), "promax")
        self.assertEqual(_codex_normalize_plan_type("user@example.com"), "")
        self.assertEqual(_codex_normalize_plan_type("has spaces"), "")
        self.assertEqual(_codex_normalize_plan_type(123), "")

        plan, uid_hash = _codex_parse_account(
            {"account": {"type": "chatgpt", "planType": "ProLite", "email": "secret@example.com"}, "userId": "u1"}
        )
        self.assertEqual(plan, "prolite")
        self.assertEqual(len(uid_hash), 16)

    def test_codex_cli_fast_false_omits_service_tier_and_fast_true_sends_turn_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with _fake_codex_cli_env(td_path, plan_type="ProLite") as (_fake_bin, _cfg_path, log_path, env):
                # 1. fast=False (default): ZERO serviceTierForTurn / serviceTier / service_tier anywhere
                cfg_off = Config(refiner=RefinerConfig(provider="codex-cli", fast=False, max_retries=0))
                ref_off = create_refiner(cfg_off, env=env, runtime_dir=td_path / "rt-off")
                self.assertIsInstance(ref_off, CodexCliRefiner)
                try:
                    res_off = ref_off.refine("hello draft", session_key="s-off")
                    self.assertEqual(res_off.used_fallback, "")
                    self.assertEqual(res_off.text, "Refined output.")
                    rt_off = ref_off.runtime_status()
                    assert rt_off is not None
                    self.assertTrue(rt_off.ready)
                    self.assertEqual(rt_off.plan_type, "prolite")
                finally:
                    ref_off.close()

                evs_off = _read_jsonl(log_path)
                raw_off = json.dumps(evs_off)
                self.assertNotIn("service_tier", raw_off)
                self.assertNotIn("serviceTier", raw_off)
                self.assertNotIn("serviceTierForTurn", raw_off)

                # 2. fast=True: ONLY turn/start carries serviceTierForTurn="priority"
                log_path.unlink()
                cfg_on = Config(refiner=RefinerConfig(provider="codex-cli", fast=True, max_retries=0))
                ref_on = create_refiner(cfg_on, env=env, runtime_dir=td_path / "rt-on")
                self.assertIsInstance(ref_on, CodexCliRefiner)
                try:
                    res_on = ref_on.refine("hello fast draft", session_key="s-on")
                    self.assertEqual(res_on.used_fallback, "")
                    self.assertEqual(res_on.text, "Refined output.")

                    # probe_ping (both handshake and live inference) MUST NEVER send serviceTierForTurn
                    st_hs, _, msg_hs = ref_on.probe_ping(allow_inference=False)
                    self.assertEqual(st_hs, "OK")
                    self.assertIn("ChatGPT plan=prolite", msg_hs)
                    st_live, _, _ = ref_on.probe_ping(allow_inference=True)
                    self.assertEqual(st_live, "OK")
                finally:
                    ref_on.close()

                evs_on = _read_jsonl(log_path)
                spawns = [ev for ev in evs_on if ev.get("event") == "spawn"]
                self.assertGreaterEqual(len(spawns), 1)
                for sp in spawns:
                    self.assertNotIn("service_tier", " ".join(sp["argv"]))  # type: ignore[arg-type]

                thread_starts = [ev for ev in evs_on if ev.get("method") == "thread/start"]
                self.assertGreaterEqual(len(thread_starts), 1)
                for ts in thread_starts:
                    ts_json = json.dumps(ts["params"])
                    self.assertNotIn("service_tier", ts_json)
                    self.assertNotIn("serviceTier", ts_json)

                turn_starts = [ev for ev in evs_on if ev.get("method") == "turn/start"]
                # First turn/start is refine() with fast=True; second is probe_ping(allow_inference=True)
                self.assertEqual(len(turn_starts), 2)
                self.assertEqual(turn_starts[0]["params"].get("serviceTierForTurn"), "priority")  # type: ignore[union-attr]
                self.assertNotIn("serviceTier", turn_starts[0]["params"])  # type: ignore[operator]
                self.assertNotIn("serviceTierForTurn", turn_starts[1]["params"])  # type: ignore[operator]

    def test_prewarm_and_daemon_sync_propagate_plan_type_and_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with _fake_codex_cli_env(
                td_path,
                plan_type="promax",
                extra_env={"DASHSCOPE_API_KEY": "sk-asr-test-key"},
            ) as (_fake_bin, _cfg_path, _log_path, env):
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", fast=False, max_retries=0))
                daemon = VoiceInputDaemon(
                    cfg,
                    env=env,
                    runtime_dir=td_path / "rt",
                    platform=_MinimalStubPlatform(),
                    asr_provider=_MinimalStubAsr(),
                )
                try:
                    assert isinstance(daemon.refiner, CodexCliRefiner)
                    # Before handshake, plan_type is absent and fast is False
                    st0 = daemon.handle_control({"cmd": "status"})
                    self.assertNotIn("plan_type", st0["pipeline"]["refiner"])
                    self.assertIs(st0["pipeline"]["refiner"]["fast"], False)

                    # Trigger background prewarm and wait for listener sync
                    synced_evt = threading.Event()
                    orig_sync = daemon._sync_codex_cli_pipeline_status

                    def _watch_sync(r):
                        orig_sync(r)
                        rt = r.runtime_status()
                        if rt is not None and rt.plan_type:
                            synced_evt.set()

                    with mock.patch.object(daemon, "_sync_codex_cli_pipeline_status", side_effect=_watch_sync):
                        daemon.refiner.prepare_session("sess-pw")
                        self.assertTrue(synced_evt.wait(timeout=8.0), "prewarm did not sync plan_type")

                    st1 = daemon.handle_control({"cmd": "status"})
                    ref1 = st1["pipeline"]["refiner"]
                    self.assertEqual(ref1["plan_type"], "promax")
                    self.assertIs(ref1["fast"], False)
                    self.assertTrue(ref1["ready"])

                    # Active usage_limit is preserved across handshake while updating plan_type
                    daemon.refiner._record_runtime_status(
                        ready=False,
                        state="error",
                        status_category="usage_limit",
                        reason="limit reached",
                    )
                    self.assertEqual(daemon.refiner.runtime_status().plan_type, "promax")  # type: ignore[union-attr]
                    daemon.refiner._record_handshake_status(model="gpt-6.1-terra", plan_type="pro")
                    rt_ul = daemon.refiner.runtime_status()
                    assert rt_ul is not None
                    self.assertFalse(rt_ul.ready)
                    self.assertEqual(rt_ul.status_category, "usage_limit")
                    self.assertEqual(rt_ul.plan_type, "pro")
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    self.assertEqual(
                        daemon.handle_control({"cmd": "status"})["pipeline"]["refiner"].get("plan_type"),
                        "pro",
                    )

                    # m1: new handshake with empty/invalid plan_type clears stale plan_type (even during usage_limit)
                    daemon.refiner._record_handshake_status(model="gpt-6.1-terra", plan_type="")
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    st_ul_cleared = daemon.handle_control({"cmd": "status"})
                    self.assertNotIn("plan_type", st_ul_cleared["pipeline"]["refiner"])

                    # Ready transition from pro -> unknown/empty also clears daemon pipeline plan_type
                    daemon.refiner._record_runtime_status(
                        ready=True, state="chatgpt", model="gpt-6.1-terra", plan_type="pro"
                    )
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    self.assertEqual(
                        daemon.handle_control({"cmd": "status"})["pipeline"]["refiner"].get("plan_type"),
                        "pro",
                    )
                    daemon.refiner._record_handshake_status(model="gpt-6.1-terra", plan_type="user@bad")
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    st_cleared = daemon.handle_control({"cmd": "status"})
                    self.assertTrue(st_cleared["pipeline"]["refiner"]["ready"])
                    self.assertNotIn("plan_type", st_cleared["pipeline"]["refiner"])
                    self.assertIsNone(
                        cli_common_mod._format_codex_cli_fast_tip(st_cleared["pipeline"], cfg=cfg)
                    )

                    # Auth failure clears plan_type from runtime_status and daemon pipeline,
                    # while consistently preserving verified codex_cli_bin across both refiner and daemon.
                    daemon.refiner._record_runtime_status(
                        ready=True,
                        state="chatgpt",
                        model="gpt-6.1-terra",
                        plan_type="prolite",
                        codex_bin="/bin/codex-verified",
                    )
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    daemon.refiner._record_runtime_status(
                        ready=False,
                        state="not_logged_in",
                        status_category="auth_error",
                        reason="not logged in",
                    )
                    rt_auth = daemon.refiner.runtime_status()
                    assert rt_auth is not None
                    self.assertEqual(rt_auth.codex_bin, "/bin/codex-verified")
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    st2 = daemon.handle_control({"cmd": "status"})
                    self.assertNotIn("plan_type", st2["pipeline"]["refiner"])
                    self.assertFalse(st2["pipeline"]["refiner"]["ready"])
                    self.assertEqual(st2["pipeline"]["refiner"]["codex_cli_bin"], "/bin/codex-verified")

                    # config_error / missing_cli without explicit codex_bin clear codex_cli_bin in both refiner & daemon
                    daemon.refiner._record_runtime_status(
                        ready=False,
                        state="error",
                        status_category="config_error",
                        reason="bad config",
                    )
                    rt_cfg_err = daemon.refiner.runtime_status()
                    assert rt_cfg_err is not None
                    self.assertEqual(rt_cfg_err.codex_bin, "")
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    st_cfg_err = daemon.handle_control({"cmd": "status"})
                    self.assertNotIn("codex_cli_bin", st_cfg_err["pipeline"]["refiner"])

                    # Stale expected_missing_seq in _record_handshake_status is rejected
                    self.assertFalse(
                        daemon.refiner._record_handshake_status(
                            model="gpt-6.1-terra", plan_type="prolite", expected_missing_seq=999
                        )
                    )
                finally:
                    daemon.close()

    def test_refine_new_worker_handshake_updates_plan_type_before_503(self) -> None:
        # m1 (r2): old worker was 'pro'; new worker handshakes as 'plus' or missing planType
        # and then fails turn/start with transient 503 -> runtime_status and daemon must drop stale 'pro'
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with _fake_codex_cli_env(
                td_path,
                plan_type="pro",
                extra_env={"DASHSCOPE_API_KEY": "sk-asr-test-key"},
            ) as (_fake_bin, cfg_json, _log_path, env):
                cfg = Config(refiner=RefinerConfig(provider="codex-cli", fast=False, max_retries=0))
                daemon = VoiceInputDaemon(
                    cfg,
                    env=env,
                    runtime_dir=td_path / "rt-503",
                    platform=_MinimalStubPlatform(),
                    asr_provider=_MinimalStubAsr(),
                )
                try:
                    assert isinstance(daemon.refiner, CodexCliRefiner)
                    # 1. Establish initial 'pro' status on worker #1
                    res_ok = daemon.refiner.refine("initial pro dictation", session_key="s-pro-1")
                    self.assertEqual(res_ok.used_fallback, "")
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    rt0 = daemon.refiner.runtime_status()
                    assert rt0 is not None
                    self.assertTrue(rt0.ready)
                    self.assertEqual(rt0.plan_type, "pro")
                    self.assertEqual(
                        daemon.handle_control({"cmd": "status"})["pipeline"]["refiner"].get("plan_type"),
                        "pro",
                    )

                    # 2. Evict worker; new worker handshakes as 'plus' then turn/start fails with 503
                    self.assertEqual(daemon.refiner.evict_connections(), 1)
                    cfg_json.write_text(
                        json.dumps(
                            {
                                "plan_type": "plus",
                                "reply_text": "Refined output.",
                                "login_mode": "chatgpt",
                                "turn_error": {"code": -32000, "message": "HTTP 503 Service Unavailable"},
                            }
                        ),
                        encoding="utf-8",
                    )
                    res_503_plus = daemon.refiner.refine("after downgrade to plus", session_key="s-503-plus")
                    self.assertEqual(res_503_plus.used_fallback, "asr_draft")

                    rt_plus = daemon.refiner.runtime_status()
                    assert rt_plus is not None
                    self.assertTrue(rt_plus.ready)
                    self.assertEqual(rt_plus.status_category, "")
                    self.assertEqual(rt_plus.plan_type, "plus")
                    # Listener already refreshed daemon.active_pipeline without waiting for status poll
                    self.assertEqual(daemon.active_pipeline["refiner"].get("plan_type"), "plus")
                    st_plus = daemon.handle_control({"cmd": "status"})
                    self.assertTrue(st_plus["pipeline"]["refiner"]["ready"])
                    self.assertEqual(st_plus["pipeline"]["refiner"].get("plan_type"), "plus")
                    self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(st_plus["pipeline"], cfg=cfg))

                    # 3. Re-establish 'pro', then evict; new worker omits planType and turn/start fails with 503
                    cfg_json.write_text(
                        json.dumps({"plan_type": "pro", "reply_text": "Refined output.", "login_mode": "chatgpt"}),
                        encoding="utf-8",
                    )
                    res_pro2 = daemon.refiner.refine("back to pro", session_key="s-pro-2")
                    self.assertEqual(res_pro2.used_fallback, "")
                    daemon._sync_codex_cli_pipeline_status(daemon.refiner)
                    self.assertEqual(daemon.active_pipeline["refiner"].get("plan_type"), "pro")

                    self.assertEqual(daemon.refiner.evict_connections(), 1)
                    cfg_json.write_text(
                        json.dumps(
                            {
                                "plan_type": None,
                                "reply_text": "Refined output.",
                                "login_mode": "chatgpt",
                                "turn_error": {"code": -32000, "message": "HTTP 503 Service Unavailable"},
                            }
                        ),
                        encoding="utf-8",
                    )
                    res_503_empty = daemon.refiner.refine("missing plan after 503", session_key="s-503-empty")
                    self.assertEqual(res_503_empty.used_fallback, "asr_draft")

                    rt_empty = daemon.refiner.runtime_status()
                    assert rt_empty is not None
                    self.assertTrue(rt_empty.ready)
                    self.assertEqual(rt_empty.status_category, "")
                    self.assertEqual(rt_empty.plan_type, "")
                    self.assertNotIn("plan_type", daemon.active_pipeline["refiner"])
                    st_empty = daemon.handle_control({"cmd": "status"})
                    self.assertTrue(st_empty["pipeline"]["refiner"]["ready"])
                    self.assertNotIn("plan_type", st_empty["pipeline"]["refiner"])
                    self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(st_empty["pipeline"], cfg=cfg))

                    # 4. Stale expected_missing_seq is ignored and usage_limit keeps ready=False while refreshing plan_type
                    daemon.refiner._record_runtime_status(
                        ready=False, state="error", status_category="usage_limit", reason="limit", plan_type="pro"
                    )
                    self.assertFalse(
                        daemon.refiner._update_runtime_plan_type("plus", expected_missing_seq=999)
                    )
                    self.assertEqual(daemon.refiner.runtime_status().plan_type, "pro")  # type: ignore[union-attr]
                    self.assertTrue(
                        daemon.refiner._update_runtime_plan_type("plus", notify_listener=True)
                    )
                    rt_ul = daemon.refiner.runtime_status()
                    assert rt_ul is not None
                    self.assertFalse(rt_ul.ready)
                    self.assertEqual(rt_ul.status_category, "usage_limit")
                    self.assertEqual(rt_ul.plan_type, "plus")
                finally:
                    daemon.close()

    def test_selftest_wav_never_inherits_fast_on_codex_cli_or_responses(self) -> None:
        # M1: selftest_wav (deliver=False & deliver=True) MUST omit Fast without mutating shared refiner.fast
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            wav_path = _write_test_wav(td_path / "sample.wav")

            # 1. codex-cli channel with fast=True
            with _fake_codex_cli_env(
                td_path,
                plan_type="pro",
                extra_env={"DASHSCOPE_API_KEY": "sk-asr-test-key"},
            ) as (_fake_bin, _cfg_path, log_path, env):
                cfg_codex = Config(
                    refiner=RefinerConfig(provider="codex-cli", fast=True, max_retries=0, include_git_status=False)
                )
                daemon_codex = VoiceInputDaemon(
                    cfg_codex,
                    env=env,
                    runtime_dir=td_path / "rt-st-codex",
                    platform=_MinimalStubPlatform(),
                    asr_provider=_MinimalStubAsr(),
                )
                try:
                    assert isinstance(daemon_codex.refiner, CodexCliRefiner)
                    self.assertIs(daemon_codex.refiner.fast, True)
                    r_dry = daemon_codex.handle_control(
                        {"cmd": "selftest_wav", "wav_path": str(wav_path), "deliver": False, "no_diag": True}
                    )
                    self.assertTrue(r_dry.get("ok"), r_dry)
                    r_deliv = daemon_codex.handle_control(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_path),
                            "deliver": True,
                            "use_live_window": True,
                            "no_diag": True,
                        }
                    )
                    self.assertTrue(r_deliv.get("ok"), r_deliv)
                    # Shared refiner state remained intact; normal refine still sends Fast
                    self.assertIs(daemon_codex.refiner.fast, True)
                    res_norm = daemon_codex.refiner.refine("normal dictation", session_key="live-1")
                    self.assertEqual(res_norm.used_fallback, "")
                finally:
                    daemon_codex.close()

                turns = [ev for ev in _read_jsonl(log_path) if ev.get("method") == "turn/start"]
                self.assertEqual(len(turns), 3)
                self.assertNotIn("serviceTierForTurn", turns[0]["params"])  # type: ignore[operator]
                self.assertNotIn("serviceTierForTurn", turns[1]["params"])  # type: ignore[operator]
                self.assertEqual(turns[2]["params"].get("serviceTierForTurn"), "priority")  # type: ignore[union-attr]

            # 2. Official OpenAI /v1/responses channel with fast=True
            captured_bodies: list[dict[str, object]] = []

            def _tx(req: HttpRequest) -> HttpResponse:
                captured_bodies.append(json.loads(req.body.decode("utf-8")))
                ev = {
                    "type": "response.completed",
                    "response": {
                        "output": [{"type": "message", "content": [{"type": "output_text", "text": "Refined."}]}],
                        "usage": {"input_tokens": 8, "output_tokens": 2},
                    },
                }
                return HttpResponse(
                    status=200,
                    headers={"content-type": "text/event-stream"},
                    body=f"event: response.completed\ndata: {json.dumps(ev)}\n\n".encode("utf-8"),
                )

            env_oai = _python_child_base_env(
                td_path,
                {"DASHSCOPE_API_KEY": "sk-asr-test-key", "OPENAI_API_KEY": "sk-oai-test-key"},
            )
            cfg_oai = Config(
                refiner=RefinerConfig(provider="openai", fast=True, max_retries=0, include_git_status=False)
            )
            ref_oai = OpenAIResponsesRefiner(cfg_oai, env=env_oai, provider_name="openai", fast=True, transport=_tx)
            daemon_oai = VoiceInputDaemon(
                cfg_oai,
                env=env_oai,
                runtime_dir=td_path / "rt-st-oai",
                platform=_MinimalStubPlatform(),
                asr_provider=_MinimalStubAsr(),
                refiner=ref_oai,
            )
            try:
                self.assertIs(ref_oai.fast, True)
                r_dry = daemon_oai.handle_control(
                    {"cmd": "selftest_wav", "wav_path": str(wav_path), "deliver": False, "no_diag": True}
                )
                self.assertTrue(r_dry.get("ok"), r_dry)
                r_deliv = daemon_oai.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_path),
                        "deliver": True,
                        "use_live_window": True,
                        "no_diag": True,
                    }
                )
                self.assertTrue(r_deliv.get("ok"), r_deliv)
                self.assertIs(ref_oai.fast, True)
                res_norm = ref_oai.refine("normal dictation", session_key="live-2")
                self.assertEqual(res_norm.used_fallback, "")
            finally:
                daemon_oai.close()

            self.assertEqual(len(captured_bodies), 3)
            self.assertNotIn("service_tier", captured_bodies[0])
            self.assertNotIn("service_tier", captured_bodies[1])
            self.assertEqual(captured_bodies[2].get("service_tier"), "priority")


class TestResponsesRefinerFast(unittest.TestCase):
    @staticmethod
    def _sse_ok_body(text: str = "Clean output.") -> bytes:
        ev = {
            "type": "response.completed",
            "response": {
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
        }
        return f"event: response.completed\ndata: {json.dumps(ev)}\n\n".encode("utf-8")

    def test_openai_official_and_chatgpt_responses_fast_semantics(self) -> None:
        captured: list[tuple[str, dict[str, object]]] = []

        def _tx(req: HttpRequest) -> HttpResponse:
            captured.append((req.url, json.loads(req.body.decode("utf-8"))))
            return HttpResponse(status=200, headers={"content-type": "text/event-stream"}, body=self._sse_ok_body())

        # 1. Official OpenAI Responses: fast=False omits service_tier; fast=True sets service_tier="priority"
        env_oai = {"OPENAI_API_KEY": "sk-oai-test-key"}
        cfg_oai_off = Config(refiner=RefinerConfig(provider="openai", fast=False, max_retries=0))
        ref_oai_off = create_refiner(cfg_oai_off, env=env_oai, transport=_tx)
        self.assertIsInstance(ref_oai_off, OpenAIResponsesRefiner)
        try:
            res = ref_oai_off.refine("draft one")
            self.assertEqual(res.used_fallback, "")
        finally:
            ref_oai_off.close()
        self.assertNotIn("service_tier", captured[-1][1])

        cfg_oai_on = Config(refiner=RefinerConfig(provider="openai", fast=True, max_retries=0))
        ref_oai_on = create_refiner(cfg_oai_on, env=env_oai, transport=_tx)
        self.assertIsInstance(ref_oai_on, OpenAIResponsesRefiner)
        try:
            res = ref_oai_on.refine("draft two")
            self.assertEqual(res.used_fallback, "")
            # probe_live_inference MUST omit service_tier even when fast=True
            st_p, _, _ = ref_oai_on.probe_live_inference()
            self.assertEqual(st_p, "OK")
        finally:
            ref_oai_on.close()
        self.assertEqual(captured[-2][0], "https://api.openai.com/v1/responses")
        self.assertEqual(captured[-2][1].get("service_tier"), "priority")
        self.assertNotIn("service_tier", captured[-1][1])

        # 2. ChatGPT OAuth: fast=True sets service_tier="priority" on refine, omitted on fast=False
        fake_tok = AccessTokenResult(
            access_token="eyJfakeaccess.payload.sig",
            profile="default",
            account_sub="sub-123",
            expires_at=int(time.time()) + 3600,
        )
        with tempfile.TemporaryDirectory() as td:
            env_cg = {"HOME": td}
            cfg_cg_on = Config(refiner=RefinerConfig(provider="chatgpt", fast=True, max_retries=0))
            ref_cg_on = create_refiner(cfg_cg_on, env=env_cg, transport=_tx)
            self.assertIsInstance(ref_cg_on, OpenAIResponsesRefiner)
            try:
                with mock.patch("agent_voice_input.refiner_responses.get_access_token", return_value=fake_tok):
                    res = ref_cg_on.refine("chatgpt fast draft")
                    self.assertEqual(res.used_fallback, "")
            finally:
                ref_cg_on.close()
            self.assertEqual(captured[-1][0], "https://api.openai.com/v1/responses")
            self.assertEqual(captured[-1][1].get("service_tier"), "priority")

        # 3. Third-party non-official Responses gateway NEVER receives service_tier even if fast=True forced
        cfg_proxy = Config(
            refiner=RefinerConfig(
                provider="openai-compatible",
                api="responses",
                base_url="https://proxy.example.com/v1",
                model="gpt-6.1-terra",
                max_retries=0,
            )
        )
        ref_proxy = OpenAIResponsesRefiner(
            cfg_proxy,
            env={"OPENAI_API_KEY": "sk-proxy-key"},
            provider_name="openai-compatible",
            fast=True,
            transport=_tx,
        )
        try:
            res = ref_proxy.refine("proxy draft")
            self.assertEqual(res.used_fallback, "")
        finally:
            ref_proxy.close()
        self.assertEqual(captured[-1][0], "https://proxy.example.com/v1/responses")
        self.assertNotIn("service_tier", captured[-1][1])

        # Also guard official provider_name="openai" with non-official URL passed directly to _build_payload
        payload_custom_url = ref_oai_on._build_payload(
            model="gpt-6.1-terra",
            effort="low",
            instructions="sys",
            context_blocks=(),
            final_block="usr",
            session_uuid="",
            url="https://thirdparty.example.com/v1/responses",
        )
        self.assertNotIn("service_tier", payload_custom_url)


class TestCodexProStartupTipAndFormatting(unittest.TestCase):
    def test_fast_tip_plan_gating_and_pipeline_row_formatting(self) -> None:
        cfg_off = Config(refiner=RefinerConfig(provider="codex-cli", fast=False))
        cfg_on = Config(refiner=RefinerConfig(provider="codex-cli", fast=True))

        def _mk_pipe(plan: str = "", *, fast: bool = False, provider: str = "codex-cli", ready: bool = True, bypassed: bool = False):
            ref = {
                "configured_provider": provider,
                "provider": provider,
                "model": "gpt-6.1-terra",
                "ready": ready,
                "bypassed": bypassed,
                "fast": fast,
            }
            if plan:
                ref["plan_type"] = plan
            return {"asr": {"provider": "dashscope", "model": "qwen3-asr-flash", "ready": True}, "refiner": ref}

        # High-tier Pro plans with fast=False -> show Tip
        for plan in ("prolite", "pro", "promax", "ProLite"):
            with self.subTest(show_tip_plan=plan):
                tip = cli_common_mod._format_codex_cli_fast_tip(_mk_pipe(plan), cfg=cfg_off)
                self.assertIsNotNone(tip)
                assert tip is not None
                self.assertIn("fast = true", tip)
                self.assertIn("~/.codex/config.toml", tip)

        # Non-Pro plans or empty -> NO Tip
        for plan in ("plus", "free", "go", "team", "enterprise", "unknown", ""):
            with self.subTest(no_tip_plan=plan):
                self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(_mk_pipe(plan), cfg=cfg_off))

        # Already enabled fast=True -> NO Tip
        self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(_mk_pipe("prolite", fast=True), cfg=cfg_on))
        self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(_mk_pipe("prolite", fast=False), cfg=cfg_on))

        # Non-codex-cli / unready / bypassed -> NO Tip
        self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(_mk_pipe("prolite", provider="chatgpt"), cfg=cfg_off))
        self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(_mk_pipe("prolite", ready=False), cfg=cfg_off))
        self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(_mk_pipe("prolite", bypassed=True), cfg=cfg_off))
        self.assertIsNone(cli_common_mod._format_codex_cli_fast_tip(None, cfg=cfg_off))

        # Refiner summary row appends ", fast" only when fast=True and ready
        rows_off = "\n".join(cli_common_mod._format_pipeline_rows(_mk_pipe("prolite", fast=False), cfg=cfg_off))
        self.assertIn("codex-cli / gpt-6.1-terra (local codex CLI login)", rows_off)
        self.assertNotIn(", fast", rows_off)

        rows_on = "\n".join(cli_common_mod._format_pipeline_rows(_mk_pipe("prolite", fast=True), cfg=cfg_on))
        self.assertIn("codex-cli / gpt-6.1-terra (local codex CLI login, fast)", rows_on)

        # m1: _CODEX_PLAN_TYPE_MSG_RE matches full token up to ';', whitespace, or EOL (never truncates pro- / pro_custom)
        m_dash = cli_ping_mod._CODEX_PLAN_TYPE_MSG_RE.search(
            "OK (12ms, app-server handshake; ChatGPT plan=pro-; model=m/low listed)"
        )
        self.assertIsNotNone(m_dash)
        assert m_dash is not None
        self.assertEqual(m_dash.group(1), "pro-")
        self.assertIsNone(
            cli_common_mod._format_codex_cli_fast_tip(_mk_pipe(), cfg=cfg_off, plan_type=m_dash.group(1))
        )

        m_custom = cli_ping_mod._CODEX_PLAN_TYPE_MSG_RE.search(
            "OK (12ms, app-server handshake; ChatGPT plan=pro_custom; model=m/low listed)"
        )
        self.assertIsNotNone(m_custom)
        assert m_custom is not None
        self.assertEqual(m_custom.group(1), "pro_custom")
        self.assertIsNone(
            cli_common_mod._format_codex_cli_fast_tip(_mk_pipe(), cfg=cfg_off, plan_type=m_custom.group(1))
        )

        self.assertIsNone(
            cli_ping_mod._CODEX_PLAN_TYPE_MSG_RE.search(
                "OK (12ms, app-server handshake; ChatGPT plan=pro.beta; model=m/low listed)"
            )
        )
        m_eol = cli_ping_mod._CODEX_PLAN_TYPE_MSG_RE.search("ChatGPT plan=pro")
        self.assertIsNotNone(m_eol)
        assert m_eol is not None
        self.assertEqual(m_eol.group(1), "pro")

    def test_startup_preflight_and_cmd_start_pro_tip_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with _fake_codex_cli_env(
                td_path,
                plan_type="prolite",
                extra_env={"DASHSCOPE_API_KEY": "sk-asr-test-key"},
            ) as (_fake_bin, cfg_json, log_path, env):
                cfg_off = Config(refiner=RefinerConfig(provider="codex-cli", fast=False))
                cfg_on = Config(refiner=RefinerConfig(provider="codex-cli", fast=True))
                creds = ProviderCredentials()

                def _ok_asr_tx(_req: HttpRequest) -> HttpResponse:
                    return HttpResponse(
                        status=200,
                        headers={},
                        body=json.dumps({"data": [{"id": "qwen3-asr-flash"}]}).encode("utf-8"),
                    )

                pipe_codex_off = {
                    "asr": {"provider": "dashscope", "model": "qwen3-asr-flash", "ready": True},
                    "refiner": {
                        "configured_provider": "codex-cli",
                        "provider": "codex-cli",
                        "model": "gpt-6.1-terra",
                        "ready": True,
                        "bypassed": False,
                        "fast": False,
                    },
                }

                # 1. preflight ping with prolite + fast=False returns a single Tip row
                rows_prolite = cli_ping_mod._run_startup_preflight_ping(
                    cfg=cfg_off,
                    creds=creds,
                    env=env,
                    pipe_info=pipe_codex_off,
                    transport=_ok_asr_tx,
                    timeout_sec=5.0,
                )
                self.assertEqual(len(rows_prolite), 1, rows_prolite)
                self.assertEqual(rows_prolite[0][0], "Tip")
                self.assertIn("prolite", rows_prolite[0][1])
                self.assertIn("fast = true", rows_prolite[0][1])

                # 2. preflight ping with prolite + fast=True returns [] (no duplicate prompt)
                pipe_codex_on = {
                    "asr": dict(pipe_codex_off["asr"]),
                    "refiner": {**pipe_codex_off["refiner"], "fast": True},
                }
                rows_fast_on = cli_ping_mod._run_startup_preflight_ping(
                    cfg=cfg_on,
                    creds=creds,
                    env=env,
                    pipe_info=pipe_codex_on,
                    transport=_ok_asr_tx,
                    timeout_sec=5.0,
                )
                self.assertEqual(rows_fast_on, [])

                # 3. preflight ping with plus or unknown pro- suffix + fast=False returns []
                for no_tip_plan in ("plus", "pro-", "pro_custom"):
                    with self.subTest(no_tip_plan=no_tip_plan):
                        cfg_json.write_text(
                            json.dumps({"plan_type": no_tip_plan, "reply_text": "Refined.", "login_mode": "chatgpt"}),
                            encoding="utf-8",
                        )
                        self.assertEqual(
                            cli_ping_mod._run_startup_preflight_ping(
                                cfg=cfg_off,
                                creds=creds,
                                env=env,
                                pipe_info=pipe_codex_off,
                                transport=_ok_asr_tx,
                                timeout_sec=5.0,
                            ),
                            [],
                        )

                # 4. B1: _cmd_start cold-start path mocks ONLY spawn_detached_daemon (NEVER subprocess.Popen),
                # does NOT prefill plan_type in daemon status, and verifies real isolated preflight discovers prolite
                cfg_json.write_text(
                    json.dumps({"plan_type": "prolite", "reply_text": "Refined.", "login_mode": "chatgpt"}),
                    encoding="utf-8",
                )
                if log_path.exists():
                    log_path.unlink()
                fake_proc = mock.Mock()
                fake_proc.poll.return_value = None
                fake_proc.pid = 7788
                buf_cold = io.StringIO()
                with (
                    mock.patch(
                        "agent_voice_input.control_ipc.probe_daemon_status",
                        return_value={"ok": False, "state": "stopped"},
                    ),
                    mock.patch("agent_voice_input.cli_run._linux_desktop_preflight", return_value=None),
                    mock.patch(
                        "agent_voice_input.cli_run._macos_gui_preflight",
                        return_value=cli_run_mod._MacosGuiPreflight(checked=True, shim_bin=Path("/bin/true"), sc_ok=False),
                    ),
                    mock.patch(
                        "agent_voice_input.platform_windows.detect_windows_bridge_hotkey_conflicts",
                        return_value=(),
                    ),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch.object(
                        cli_run_mod._os_compat,
                        "spawn_detached_daemon",
                        return_value=fake_proc,
                    ),
                    mock.patch(
                        "agent_voice_input.control_ipc.send_control_command",
                        return_value={
                            "ok": True,
                            "pid": 7788,
                            "shim_ok": True,
                            "pipeline": {
                                "asr": dict(pipe_codex_off["asr"]),
                                "refiner": dict(pipe_codex_off["refiner"]),
                            },
                        },
                    ),
                    contextlib.redirect_stdout(buf_cold),
                ):
                    rc_cold = cli_run_mod._cmd_start(
                        argparse.Namespace(config=None),
                        env,
                        cfg=cfg_off,
                        ping_transport=_ok_asr_tx,
                    )
                self.assertEqual(rc_cold, 0)
                out_cold = buf_cold.getvalue()
                self.assertIn("ChatGPT prolite plan detected", out_cold)
                self.assertEqual(out_cold.count("fast = true"), 1, out_cold)
                self.assertNotIn("WARN", out_cold)
                cold_rpcs = [ev.get("method") for ev in _read_jsonl(log_path) if ev.get("event") == "rpc"]
                self.assertIn("account/read", cold_rpcs)

                # 5. _cmd_start already-running path with plan_type="pro" emits Tip once
                buf_run = io.StringIO()
                with (
                    mock.patch(
                        "agent_voice_input.control_ipc.probe_daemon_status",
                        return_value={
                            "ok": True,
                            "pid": 7788,
                            "state": "idle",
                            "pipeline": {
                                "asr": dict(pipe_codex_off["asr"]),
                                "refiner": {**pipe_codex_off["refiner"], "plan_type": "pro"},
                            },
                        },
                    ),
                    contextlib.redirect_stdout(buf_run),
                ):
                    rc_run = cli_run_mod._cmd_start(argparse.Namespace(config=None), env, cfg=cfg_off)
                self.assertEqual(rc_run, 0)
                out_run = buf_run.getvalue()
                self.assertEqual(out_run.count("fast = true"), 1, out_run)
                self.assertIn("ChatGPT pro plan detected", out_run)


if __name__ == "__main__":
    unittest.main()
