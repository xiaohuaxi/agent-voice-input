"""Offline end-to-end tests for Slice B: inline hotword prompt wiring, refiners, daemon, CLI & privacy."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
import struct
import sys
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_voice_input import cli_run, prompts  # noqa: E402
from agent_voice_input.asr_providers import (  # noqa: E402
    AsrContext,
    AsrResult,
    BaseAsrProvider,
    GeminiAudioProvider,
)
from agent_voice_input.cancel import CancelToken  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    ArchiveConfig,
    AsrConfig,
    Config,
    GeneralHistoryConfig,
    HotwordsConfig,
    RefinerConfig,
    UiConfig,
    resolve_credentials,
)
from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    _Stage1State,
    _resolve_recent_utterance_scope_key,
    build_pipeline_summary,
    finalize_commit_slot_outcome,
    run_pipeline_once,
)
from agent_voice_input.general_history import normalize_app_bucket_id  # noqa: E402
from agent_voice_input.hotwords import load_hotwords_table  # noqa: E402
from agent_voice_input.http_transport import HttpRequest, HttpResponse  # noqa: E402
from agent_voice_input.inline_hotwords import (  # noqa: E402
    InlineHotwordOp,
    InlineHotwordParseResult,
    RecentUtterance,
    RecentUtteranceBuffer,
    SECRET_REJECTED_REASON,
    SECRET_REJECTED_TOAST,
    build_inline_hotwords_turn_suffix,
)
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner import GeminiRefiner, OpenAICompatibleRefiner  # noqa: E402
from agent_voice_input.refiner_agy import (  # noqa: E402
    AgyRefiner,
    _AGY_AGENT_MD_CONTENT,
    _AGY_MAX_PROMPT_BYTES,
    _AGY_PROMPT_PREFIX,
    _agy_final_block_candidates,
    _agy_fit_full_prompt,
    _agy_replace_task_reminder,
)
from agent_voice_input.refiner_codex_cli import (  # noqa: E402
    CodexCliRefiner,
    _CODEX_BASE_OVERRIDE,
    _CODEX_BASE_OVERRIDE_INLINE,
    _CODEX_DEVELOPER_OVERRIDE,
    _CODEX_DEVELOPER_OVERRIDE_INLINE,
)
from agent_voice_input.refiner_core import (  # noqa: E402
    RefinerResult,
    _is_protocol_block_echo,
    build_final_refiner_block,
    build_refiner_request_blocks,
    format_personal_dictation_chunk,
    resolve_refiner_prompt,
)
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_model import SessionMatch, SessionSnapshot  # noqa: E402
from tests.test_agy_refiner import _make_fake_agy, _read_jsonl  # noqa: E402
from tests.test_windows_m3_local_cli_refiners import _python_child_base_env  # noqa: E402


def _make_voiced_wav(duration_sec: float = 0.6, freq: float = 440.0, amp: float = 0.25) -> bytes:
    sr = 16000
    n = int(sr * duration_sec)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            sample = int(max(-32767, min(32767, amp * 32767.0 * math.sin(2.0 * math.pi * freq * i / sr))))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _json_resp(payload: dict[str, Any], status: int = 200) -> HttpResponse:
    return HttpResponse(status, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8"))


def _sse_resp(text: str) -> HttpResponse:
    ev_delta = json.dumps({"type": "response.output_text.delta", "delta": text}, ensure_ascii=False)
    ev_done = json.dumps(
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 12,
                    "input_tokens_details": {"cached_tokens": 80},
                },
            },
        },
        ensure_ascii=False,
    )
    body = f"event: response.output_text.delta\ndata: {ev_delta}\n\nevent: response.completed\ndata: {ev_done}\n\n"
    return HttpResponse(200, {"content-type": "text/event-stream"}, body.encode("utf-8"))


def _ops_tag(*ops: dict[str, Any]) -> str:
    return f"<avi_hotword_ops>{json.dumps({'v': 1, 'ops': list(ops)}, ensure_ascii=False)}</avi_hotword_ops>"


class _SeqAsr(BaseAsrProvider):
    provider_name = "fake"

    def __init__(self, drafts: list[str]) -> None:
        self._drafts = list(drafts)
        self._idx = 0

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | None = None,
        is_cancelled=None,
        cancel_token=None,
    ) -> AsrResult:
        _ = (wav_bytes, context, is_cancelled, cancel_token)
        text = self._drafts[min(self._idx, len(self._drafts) - 1)]
        self._idx += 1
        return AsrResult(text=text, provider="fake", model="fake-asr", latency_ms=5)


class _ScriptedPlatform:
    def __init__(self, win: ForegroundWindow | None = None) -> None:
        self.win = win or ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
        self.deliver_calls: list[dict[str, Any]] = []
        self.hud_calls: list[dict[str, Any]] = []
        self.clipboard_touched: int = 0

    def get_foreground_window(self) -> ForegroundWindow:
        return self.win

    def deliver_text(self, text: str, **kw: Any) -> PasteOutcome:
        self.deliver_calls.append({"text": text, **kw})
        self.clipboard_touched += 1
        if kw.get("clipboard_only"):
            return PasteOutcome(False, True, "clipboard_only", self.win.process, False)
        return PasteOutcome(True, True, "ok", self.win.process, True)

    def hud(self, state: str, **kw: Any) -> None:
        self.hud_calls.append({"state": state, **kw})

    def show_hud(self, state: str, **kw: Any) -> None:
        self.hud(state, **kw)

    def hide_hud(self, *args: Any, **kw: Any) -> None:
        self.hud_calls.append({"state": "_hide", "args": args, **kw})

    def beep(self, *args: Any, **kw: Any) -> None:
        pass

    def shim_health(self) -> tuple[bool, str]:
        return True, ""

    def close(self, *, deadline: float | None = None) -> None:
        _ = deadline


def _run_daemon_turn(
    daemon: VoiceInputDaemon,
    wav_bytes: bytes,
    *,
    seq_id: int,
    win: ForegroundWindow,
    silent_hud: bool = False,
    no_paste: bool = False,
) -> _QueuedUtterance:
    task = _QueuedUtterance(
        seq_id=seq_id,
        raw_wav=wav_bytes,
        audio_source="fake",
        origin_win=win,
        enqueued_ts=daemon.clock_fn(),
        cancel_token=CancelToken(),
        no_paste=no_paste,
        silent_hud=silent_hud,
    )
    with daemon._commit_cv:
        daemon._enqueue_utterance_locked(task)
        done = daemon._commit_cv.wait_for(lambda: task.commit_done, timeout=10.0)
    if not done:
        raise TimeoutError(f"daemon utterance seq_id={seq_id} timed out")
    # Deterministic barrier: wait for _publish_utterance_outcome to release _hud_lock after HUD emission
    with daemon._hud_lock:
        pass
    return task


def _env_for_home(home: Path) -> dict[str, str]:
    app_dir = home / ".agent-voice-input"
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home),
        "AGENT_VOICE_INPUT_HOME": str(app_dir),
        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(app_dir / "runtime"),
        "OPENAI_API_KEY": "sk-test-openai-placeholder-key-1234",
        "GEMINI_API_KEY": "gem-test-placeholder-key-12345678",
    }


class TestPromptAndChannelInjection(unittest.TestCase):
    """Static system prompt wiring across all 4 text refiner channel families + single-hop exclusion."""

    def test_append_inline_hotwords_addendum_contract(self) -> None:
        base = "BASE PROMPT"
        self.assertEqual(prompts.append_inline_hotwords_addendum(base, enabled=False), base)
        with_add = prompts.append_inline_hotwords_addendum(base, enabled=True)
        self.assertEqual(with_add, f"{base}{prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM}")
        # Idempotent if full addendum block is already present (with or without leading blank lines)
        self.assertEqual(prompts.append_inline_hotwords_addendum(with_add, enabled=True), with_add)
        stripped_block = f"{base}\n{prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM.strip()}"
        self.assertEqual(prompts.append_inline_hotwords_addendum(stripped_block, enabled=True), stripped_block)

        # Mere mention of the protocol tag name in base prompt or user extra_instructions MUST NOT skip the full block
        mention_base = f"{base}\nRespect the rules in <personal_hotword_command_exception>."
        self.assertEqual(
            prompts.append_inline_hotwords_addendum(mention_base, enabled=True),
            f"{mention_base}{prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM}",
        )
        extra_mention = ("Respect the rules in <personal_hotword_command_exception>",)
        cfg_extra_on = Config(
            refiner=RefinerConfig(extra_instructions=extra_mention),
            hotwords=HotwordsConfig(inline_commands=True),
        )
        cfg_extra_off = Config(
            refiner=RefinerConfig(extra_instructions=extra_mention),
            hotwords=HotwordsConfig(inline_commands=False),
        )
        for mode in ("agent", "general"):
            p_extra_off = resolve_refiner_prompt(cfg_extra_off, mode=mode)
            p_extra_on = resolve_refiner_prompt(cfg_extra_on, mode=mode)
            self.assertNotEqual(p_extra_on, p_extra_off)
            self.assertEqual(p_extra_on, f"{p_extra_off}{prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM}")

        cfg_on = Config(hotwords=HotwordsConfig(inline_commands=True))
        cfg_off = Config(hotwords=HotwordsConfig(inline_commands=False))
        for mode in ("agent", "general"):
            p_off = resolve_refiner_prompt(cfg_off, mode=mode)
            p_on = resolve_refiner_prompt(cfg_on, mode=mode)
            self.assertNotIn("<personal_hotword_command_exception>", p_off)
            self.assertEqual(p_on, f"{p_off}{prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM}")
            self.assertEqual(resolve_refiner_prompt(cfg_on, mode=mode, inline_hotwords_enabled=False), p_off)

    def test_openai_responses_chat_and_gemini_stage2_static_prompt_and_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _env_for_home(Path(td))
            cfg_on = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            cfg_off = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=False),
            )

            # 1. OpenAIResponsesRefiner: static instructions across turns, multilingual AI-native (no <avi_vocab_gate>)
            seen_resp: list[dict[str, Any]] = []

            def _resp_tx(req: HttpRequest) -> HttpResponse:
                body = json.loads(req.body.decode("utf-8"))
                seen_resp.append(body)
                user_txt = body["input"][-1]["content"][0]["text"]
                if "KestrelDB" in user_txt:
                    out = _ops_tag({"op": "add_term", "term": "KestrelDB"})
                else:
                    out = "今天去喝咖啡。"
                return _sse_resp(out)

            r_on = OpenAIResponsesRefiner(cfg_on, env=env, transport=_resp_tx)
            r_off = OpenAIResponsesRefiner(cfg_off, env=env, transport=_resp_tx)
            try:
                res1 = r_on.refine("今天去喝咖啡", mode="general")
                res2 = r_on.refine("add KestrelDB to hotwords", mode="general")
                res3 = r_off.refine("add KestrelDB to hotwords", mode="general")
            finally:
                r_on.close()
                r_off.close()

            self.assertEqual(len(seen_resp), 3)
            # Static instructions across normal (turn 1) and command (turn 2) turns; zero <avi_vocab_gate>
            self.assertEqual(seen_resp[0]["instructions"], seen_resp[1]["instructions"])
            self.assertIn("<personal_hotword_command_exception>", seen_resp[0]["instructions"])
            self.assertNotIn("<avi_vocab_gate>", seen_resp[0]["input"][-1]["content"][0]["text"])
            self.assertNotIn("<avi_vocab_gate>", seen_resp[1]["input"][-1]["content"][0]["text"])
            # Disabled config omits addendum and ignores sentinel parsing
            self.assertNotIn("<personal_hotword_command_exception>", seen_resp[2]["instructions"])
            self.assertNotIn("<avi_vocab_gate>", seen_resp[2]["input"][-1]["content"][0]["text"])
            # Turn 2 English pure_command: empty text, NO retry (only 1 call for turn 2), NO draft backfill
            self.assertEqual(res1.text, "今天去喝咖啡。")
            self.assertEqual(res2.text, "")
            self.assertFalse(res2.draft_backfilled)
            self.assertIsNotNone(res2.inline_hotwords)
            assert res2.inline_hotwords is not None
            self.assertEqual(res2.inline_hotwords.kind, "pure_command")
            self.assertEqual(res2.inline_hotwords.ops, (InlineHotwordOp(op="add_term", term="KestrelDB"),))
            self.assertIn("<avi_hotword_ops>", res3.text)

            # 2. Chat Completions (OpenAICompatibleRefiner)
            chat_reqs: list[dict[str, Any]] = []

            def _chat_tx(req: HttpRequest) -> HttpResponse:
                body = json.loads(req.body.decode("utf-8"))
                chat_reqs.append(body)
                return _json_resp(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": "帮我看下配置。\n" + _ops_tag({"op": "add_term", "term": "KestrelDB"})
                                }
                            }
                        ]
                    }
                )

            cfg_chat = Config(
                refiner=RefinerConfig(provider="openai-compatible", base_url="http://127.0.0.1:8080/v1", model="local"),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            r_chat = OpenAICompatibleRefiner(cfg_chat, env={}, transport=_chat_tx)
            try:
                res_chat = r_chat.refine("帮我看下配置，顺便把 KestrelDB 加到热词", mode="agent")
            finally:
                r_chat.close()
            self.assertIn("<personal_hotword_command_exception>", chat_reqs[0]["messages"][0]["content"])
            self.assertNotIn("<avi_vocab_gate>", chat_reqs[0]["messages"][1]["content"])
            self.assertEqual(res_chat.text, "帮我看下配置。")
            self.assertIsNotNone(res_chat.inline_hotwords)
            assert res_chat.inline_hotwords is not None
            self.assertEqual(res_chat.inline_hotwords.kind, "mixed")

            # 3. Stage 2 GeminiRefiner
            gem_reqs: list[dict[str, Any]] = []

            def _gem_tx(req: HttpRequest) -> HttpResponse:
                gem_reqs.append(json.loads(req.body.decode("utf-8")))
                return _json_resp(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [{"text": _ops_tag({"op": "add_term", "term": "KestrelDB"})}]
                                }
                            }
                        ]
                    }
                )

            cfg_gem = Config(refiner=RefinerConfig(provider="gemini"), hotwords=HotwordsConfig(inline_commands=True))
            r_gem = GeminiRefiner(cfg_gem, resolve_credentials(cfg_gem, env), env=env, transport=_gem_tx)
            try:
                res_gem = r_gem.refine("把 KestrelDB 加进热词库", mode="agent")
            finally:
                r_gem.close()
            self.assertIn("<personal_hotword_command_exception>", gem_reqs[0]["systemInstruction"]["parts"][0]["text"])
            self.assertEqual(res_gem.text, "")
            self.assertEqual(len(gem_reqs), 1)
            assert res_gem.inline_hotwords is not None
            self.assertEqual(res_gem.inline_hotwords.kind, "pure_command")

            # 4. Single-hop GeminiAudioProvider MUST remain completely untouched
            sh_reqs: list[dict[str, Any]] = []

            def _sh_tx(req: HttpRequest) -> HttpResponse:
                sh_reqs.append(json.loads(req.body.decode("utf-8")))
                return _json_resp({"candidates": [{"content": {"parts": [{"text": "单跳结果"}]}}]})

            cfg_sh = Config(hotwords=HotwordsConfig(inline_commands=True))
            cfg_sh.asr.provider = "gemini"
            sh_asr = GeminiAudioProvider(cfg_sh, resolve_credentials(cfg_sh, env), env=env, transport=_sh_tx)
            sh_res = sh_asr.transcribe(_make_voiced_wav(), context=AsrContext(mode="agent"))
            self.assertEqual(sh_res.text, "单跳结果")
            self.assertNotIn(
                "<personal_hotword_command_exception>", sh_reqs[0]["systemInstruction"]["parts"][0]["text"]
            )

    def test_codex_cli_dual_override_static_and_disabled_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = _env_for_home(Path(td))
            calls: list[dict[str, Any]] = []

            def _fake_session(
                self_ref: CodexCliRefiner, **kw: Any
            ) -> tuple[str, str, int, str, str, tuple[int | None, int | None, int | None, int | None], int | None, int, str]:
                _ = self_ref
                builder = kw.get("turn_text_builder")
                built = builder(1, "gpt-6.1-terra", "low") if callable(builder) else ("", "", "", True)
                resume_tid = str(built[0]) if built else ""
                turn_txt = str(built[2]) if len(built) > 2 else ""
                rec = dict(kw)
                rec["turn_text"] = turn_txt
                rec["resume_tid"] = resume_tid
                calls.append(rec)
                if "Antigravity" in turn_txt and kw.get("developer_instructions") == _CODEX_DEVELOPER_OVERRIDE_INLINE:
                    out_txt = _ops_tag({"op": "add_term", "term": "Antigravity"})
                else:
                    out_txt = "常规输出"
                return (out_txt, resume_tid or "thr-1", 1, "gpt-6.1-terra", "low", (100, 80, 10, 0), 100, 1, "plus")

            cfg_on = Config(
                refiner=RefinerConfig(provider="codex-cli", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            cfg_off = Config(
                refiner=RefinerConfig(provider="codex-cli", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=False),
            )
            ref_on = CodexCliRefiner(cfg_on, env=env, runtime_dir=rt)
            ref_off = CodexCliRefiner(cfg_off, env=env, runtime_dir=rt)
            try:
                with (
                    patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=("fake-codex", "")),
                    patch.object(CodexCliRefiner, "_run_app_server_session", new=_fake_session),
                ):
                    r1 = ref_on.refine("今天写完测试", session_key="s1", mode="agent")
                    r2 = ref_on.refine("add Antigravity to hotwords", session_key="s1", mode="agent")
                    r3 = ref_off.refine("add Antigravity to hotwords", session_key="s2", mode="agent")
            finally:
                ref_on.close()
                ref_off.close()

            self.assertEqual(len(calls), 3)
            # Cross-turn static instructions & thread reuse on s1; zero <avi_vocab_gate> anywhere
            self.assertEqual(calls[0]["base_instructions"], calls[1]["base_instructions"])
            self.assertEqual(calls[0]["developer_instructions"], _CODEX_DEVELOPER_OVERRIDE_INLINE)
            self.assertEqual(calls[1]["developer_instructions"], _CODEX_DEVELOPER_OVERRIDE_INLINE)
            self.assertNotIn("avi_vocab_gate", _CODEX_BASE_OVERRIDE_INLINE)
            self.assertNotIn("avi_vocab_gate", _CODEX_DEVELOPER_OVERRIDE_INLINE)
            self.assertIn(_CODEX_BASE_OVERRIDE_INLINE, calls[0]["base_instructions"])
            self.assertEqual(calls[1]["resume_tid"], "thr-1")
            self.assertNotIn("<avi_vocab_gate>", calls[1]["turn_text"])
            self.assertNotIn("<avi_vocab_gate>", calls[2]["turn_text"])
            # Pure command did not retry or backfill
            self.assertEqual(r1.text, "常规输出")
            self.assertEqual(r2.text, "")
            self.assertFalse(r2.draft_backfilled)
            assert r2.inline_hotwords is not None
            self.assertEqual(r2.inline_hotwords.kind, "pure_command")
            # Disabled config uses original overrides untouched
            self.assertEqual(calls[2]["developer_instructions"], _CODEX_DEVELOPER_OVERRIDE)
            self.assertIn(_CODEX_BASE_OVERRIDE, calls[2]["base_instructions"])
            self.assertNotIn("<personal_hotword_command_exception>", calls[2]["base_instructions"])
            self.assertEqual(r3.text, "常规输出")

    def test_agy_system_prompt_append_and_budget_trim_drops_recent_and_syncs_grounding(self) -> None:
        # 1. _agy_replace_task_reminder preserves trailing <recent_dictation> suffix
        recent_suffix = '\n<recent_dictation read_only="true">\n#1 draft: 用派托吃跑训练\n</recent_dictation>'
        fin = build_final_refiner_block("add PyTorch to hotwords", inline_hotwords_suffix=recent_suffix)
        replaced = _agy_replace_task_reminder(fin, "<task_reminder>CUSTOM_REMINDER</task_reminder>")
        self.assertIn("<task_reminder>CUSTOM_REMINDER</task_reminder>", replaced)
        self.assertTrue(replaced.endswith(recent_suffix))

        # 2. _agy_fit_full_prompt drops <recent_dictation> FIRST near 175 KB ceiling WITHOUT setting static_trimmed
        sys_p = resolve_refiner_prompt(Config(hotwords=HotwordsConfig(inline_commands=True)), mode="agent")
        near_overhead = (
            len(f"[avi-refiner]\n{sys_p}\n\n".encode("utf-8"))
            + len(fin.encode("utf-8"))
            + len("<session_reference_log>\n\n</session_reference_log>\n\n".encode("utf-8"))
        )
        near_limit_ctx = "<session_reference_log>\n" + ("x" * (_AGY_MAX_PROMPT_BYTES - near_overhead + 40)) + "\n</session_reference_log>"
        static_trimmed_near = [True]
        fitted_near, _, _, trimmed_near = _agy_fit_full_prompt(
            sys_p,
            (near_limit_ctx,),
            fin,
            "add PyTorch to hotwords",
            inline_hotwords_suffix=recent_suffix,
            max_bytes=_AGY_MAX_PROMPT_BYTES,
            static_trimmed_out=static_trimmed_near,
        )
        self.assertTrue(trimmed_near)
        self.assertFalse(static_trimmed_near[0])
        self.assertIn(near_limit_ctx, fitted_near)
        self.assertNotIn('<recent_dictation read_only="true">', fitted_near)
        self.assertLessEqual(len(fitted_near.encode("utf-8")), _AGY_MAX_PROMPT_BYTES)

        fat_final = build_final_refiner_block(
            "add PyTorch to hotwords",
            git_context="M " + ("a" * (_AGY_MAX_PROMPT_BYTES + 1024)),
            inline_hotwords_suffix=recent_suffix,
        )
        fitted_fat, _, _, trimmed_fat = _agy_fit_full_prompt(
            sys_p,
            (),
            fat_final,
            "add PyTorch to hotwords",
            inline_hotwords_suffix=recent_suffix,
            max_bytes=_AGY_MAX_PROMPT_BYTES,
        )
        self.assertTrue(trimmed_fat)
        self.assertNotIn('<recent_dictation read_only="true">', fitted_fat)
        self.assertLessEqual(len(fitted_fat.encode("utf-8")), _AGY_MAX_PROMPT_BYTES)

        # 3. AgyRefiner.refine wires system_prompt_append, returns pure_command with 0 retry,
        #    and syncs grounding_recent=() when <recent_dictation> is dropped by 175 KB budget!
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = _env_for_home(Path(td))
            acp_calls: list[dict[str, Any]] = []

            def _fake_acp(
                self_ref: AgyRefiner, **kw: Any
            ) -> tuple[str, str, str, tuple[int | None, int | None, int | None, int | None], int]:
                _ = self_ref
                acp_calls.append(dict(kw))
                if kw.get("sys_prompt_appended_out") is not None:
                    kw["sys_prompt_appended_out"][0] = True
                ptxt = str(kw.get("prompt_text") or "")
                if "KestrelDB" in ptxt and len(acp_calls) == 2:
                    return (
                        _ops_tag({"op": "add_term", "term": "KestrelDB"}),
                        "cid-1",
                        "gemini-4-hydrogen",
                        (120, 100, 12, 0),
                        0,
                    )
                if "map previous word to PyTorch" in ptxt:
                    return (
                        _ops_tag({"op": "add_alias", "term": "PyTorch", "alias": "派托吃"}),
                        "cid-trim",
                        "gemini-4-hydrogen",
                        (120, 100, 12, 0),
                        0,
                    )
                return "普通结果", "cid-1", "gemini-4-hydrogen", (120, 100, 12, 0), 0

            cfg_on = Config(
                refiner=RefinerConfig(provider="agy", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            cfg_off = Config(
                refiner=RefinerConfig(provider="agy", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=False),
            )
            ref_on = AgyRefiner(cfg_on, env=env, runtime_dir=rt)
            ref_off = AgyRefiner(cfg_off, env=env, runtime_dir=rt)
            recent_item = (
                RecentUtterance(draft="用派托吃跑训练", final="用派托吃跑训练。", timestamp=1.0, mode="agent", scope_key="s"),
            )
            try:
                with (
                    patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=("fake-agy", "")),
                    patch.object(AgyRefiner, "_run_acp_session", new=_fake_acp),
                ):
                    r1 = ref_on.refine("普通一句话", session_key="agy-s1", mode="agent")
                    r2 = ref_on.refine("add KestrelDB to hotwords", session_key="agy-s1", mode="agent", recent_utterances=recent_item)
                    r3 = ref_off.refine("add KestrelDB to hotwords", session_key="agy-s2", mode="agent", recent_utterances=recent_item)
                    # Budget-trimmed turn: huge fallback_context forces <recent_dictation> drop ->
                    # "派托吃" MUST NOT ground when dropped!
                    r4 = ref_on.refine(
                        "map previous word to PyTorch in hotwords",
                        session_key="agy-trim",
                        mode="agent",
                        fallback_context="z" * (_AGY_MAX_PROMPT_BYTES + 2000),
                        recent_utterances=recent_item,
                    )
            finally:
                ref_on.close()
                ref_off.close()

            self.assertEqual(len(acp_calls), 4)
            self.assertIn("<personal_hotword_command_exception>", acp_calls[0]["system_prompt_append"])
            # Warm resume reuses cid-1 without re-sending system_prompt_append; includes <recent_dictation>
            self.assertEqual(acp_calls[1]["conversation_id"], "cid-1")
            self.assertIn('<recent_dictation read_only="true">', acp_calls[1]["prompt_text"])
            self.assertNotIn("<personal_hotword_command_exception>", acp_calls[2]["system_prompt_append"])
            self.assertNotIn("<recent_dictation", acp_calls[2]["prompt_text"])
            self.assertEqual(r1.text, "普通结果")
            self.assertEqual(r2.text, "")
            self.assertFalse(r2.draft_backfilled)
            assert r2.inline_hotwords is not None
            self.assertEqual(r2.inline_hotwords.kind, "pure_command")
            self.assertEqual(r3.text, "普通结果")
            # Turn 4: <recent_dictation> dropped by 175 KB guard -> grounding synced to () ->
            # alias "派托吃" rejected AND utterance backfilled (anti-swallow)!
            self.assertNotIn('<recent_dictation read_only="true">', acp_calls[3]["prompt_text"])
            self.assertEqual(r4.text, "map previous word to PyTorch in hotwords")
            self.assertTrue(r4.draft_backfilled)
            assert r4.inline_hotwords is not None
            self.assertEqual(r4.inline_hotwords.kind, "normal")
            self.assertEqual(r4.inline_hotwords.ops, ())
            self.assertTrue(any("ungrounded alias" in r for r in r4.inline_hotwords.rejected_reasons))

    def test_malformed_and_non_trailing_sentinels_are_stripped_and_never_swallow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _env_for_home(Path(td))
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            outputs = [
                # 1. Non-trailing sentinel in middle of body -> stripped, ops rejected, body preserved
                "请帮我修一下" + _ops_tag({"op": "add_term", "term": "InjectedMid"}) + "登录页。",
                # 2. Multiple sentinel blocks -> stripped, ops rejected, body preserved
                "请帮我修一下登录页。\n"
                + _ops_tag({"op": "add_term", "term": "First"})
                + "\n"
                + _ops_tag({"op": "add_term", "term": "Second"}),
                # 3. Ungrounded remove_term with empty body -> anti-swallow backfills asr_draft!
                _ops_tag({"op": "remove_term", "term": "HallucinatedTerm"}),
            ]
            idx = {"n": 0}

            def _tx(_req: HttpRequest) -> HttpResponse:
                out = outputs[idx["n"]]
                idx["n"] += 1
                return _sse_resp(out)

            ref = OpenAIResponsesRefiner(cfg, env=env, transport=_tx)
            try:
                res_mid = ref.refine("请帮我修一下登录页", mode="agent")
                res_multi = ref.refine("请帮我修一下登录页", mode="agent")
                res_ungrounded = ref.refine("请帮我修一下登录页", mode="agent")
            finally:
                ref.close()

            self.assertEqual(res_mid.text, "请帮我修一下登录页。")
            self.assertNotIn("<avi_hotword_ops>", res_mid.text)
            assert res_mid.inline_hotwords is not None
            self.assertEqual(res_mid.inline_hotwords.kind, "normal")
            self.assertEqual(res_mid.inline_hotwords.ops, ())
            self.assertEqual(res_mid.inline_hotwords.parse_error, "sentinel must appear at end of output")

            self.assertEqual(res_multi.text, "请帮我修一下登录页。")
            assert res_multi.inline_hotwords is not None
            self.assertEqual(res_multi.inline_hotwords.kind, "normal")
            self.assertEqual(res_multi.inline_hotwords.ops, ())
            self.assertEqual(res_multi.inline_hotwords.parse_error, "multiple sentinel blocks")

            self.assertEqual(res_ungrounded.text, "请帮我修一下登录页")
            self.assertTrue(res_ungrounded.draft_backfilled)
            assert res_ungrounded.inline_hotwords is not None
            self.assertEqual(res_ungrounded.inline_hotwords.kind, "normal")
            self.assertEqual(res_ungrounded.inline_hotwords.ops, ())

    def test_abnormal_sentinel_remnants_and_recent_echo_end_to_end(self) -> None:
        # High 3: All 4 GPT Astra abnormal sentinel remnants end-to-end through _run_refiner_retry_loop
        with tempfile.TemporaryDirectory() as td:
            env = _env_for_home(Path(td))
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            remnant_outputs = [
                # 1. Valid sentinel + trailing period (no prose) -> backfill asr_draft
                _ops_tag({"op": "add_term", "term": "Qdrant"}) + "。",
                # 2. Valid sentinel + truncated closing tag -> backfill asr_draft
                _ops_tag({"op": "add_term", "term": "Qdrant"}) + "</avi_hotword_ops",
                # 3. Orphan JSON payload with close tag only -> backfill asr_draft
                '{"v":1,"ops":[{"op":"add_term","term":"Qdrant"}]}</avi_hotword_ops>',
                # 4. Truncated opening tag without '>' -> backfill asr_draft
                "<avi_hotword_ops",
                # 5. Vocab echo + trailing punct after anomalous sentinel -> refiner_core safety net backfills
                '<vocabulary_hints read_only="true">Qdrant</vocabulary_hints> 。\n<avi_hotword_ops',
                # 6. Abnormal remnant WITH real business prose -> preserves real prose, drops ops
                '帮我看下配置。\n{"v":1,"ops":[{"op":"add_term","term":"Qdrant"}]}</avi_hotword_ops>',
                # 7. Draft containing <avi_hotword_ops> replaced by pure protocol -> backfills draft, drops ops
                _ops_tag({"op": "add_term", "term": "Qdrant"}),
            ]
            idx = {"n": 0}

            def _tx(_req: HttpRequest) -> HttpResponse:
                out = remnant_outputs[idx["n"]]
                idx["n"] += 1
                return _sse_resp(out)

            ref = OpenAIResponsesRefiner(cfg, env=env, transport=_tx)
            try:
                for i in range(5):
                    res = ref.refine("把 Qdrant 加进词库", mode="agent", vocabulary_hints="Qdrant")
                    self.assertEqual(res.text, "把 Qdrant 加进词库", f"case {i}")
                    self.assertTrue(res.draft_backfilled, f"case {i}")
                    self.assertEqual(res.used_fallback, "", f"case {i}")
                    assert res.inline_hotwords is not None
                    self.assertEqual(res.inline_hotwords.kind, "normal", f"case {i}")
                    self.assertEqual(res.inline_hotwords.ops, (), f"case {i}")

                res_prose = ref.refine("帮我看下配置，把 Qdrant 加进词库", mode="agent")
                self.assertEqual(res_prose.text, "帮我看下配置。")
                self.assertFalse(res_prose.draft_backfilled)
                assert res_prose.inline_hotwords is not None
                self.assertEqual(res_prose.inline_hotwords.ops, ())

                res_lit = ref.refine("请说明 <avi_hotword_ops> 标签的格式", mode="agent")
                self.assertEqual(res_lit.text, "请说明 <avi_hotword_ops> 标签的格式")
                self.assertEqual(res_lit.used_fallback, "")
                assert res_lit.inline_hotwords is not None
                self.assertEqual(res_lit.inline_hotwords.kind, "normal")
                self.assertEqual(res_lit.inline_hotwords.ops, ())
            finally:
                ref.close()

        # High 5: Partial <recent_dictation> echo (tags, close tag, injected record lines) rejected
        # with ops discarded AND stateful AgyRefiner thread commit blocked!
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = _env_for_home(Path(td))
            recent = (
                RecentUtterance(draft="前次私聊", final="前次私聊终稿", timestamp=1.0, mode="general", scope_key="s"),
            )
            echo_outputs = [
                "新正文\n#1 draft: 前次私聊\n</recent_dictation>\n" + _ops_tag({"op": "add_term", "term": "Qdrant"}),
                "新正文\n<recent_dictation>前次私聊</recent_dictation>",
                "新正文\n#1 final: 前次私聊终稿",
                "新正文 #1 draft: 前次私聊",
                # TTL-expired stateful reuse (recent_utterances=()): line-start #1 draft: / #2final: still blocked
                "新正文\n#1 draft:TTL过期历史",
                "新正文\n#2final : TTL过期终稿",
                # Legitimate draft containing literal tags/prefix -> NOT rejected
                "说明一下 </recent_dictation> 和 #1 draft: 我的示例",
            ]
            echo_idx = {"n": 0}

            def _fake_acp(
                self_ref: AgyRefiner, **kw: Any
            ) -> tuple[str, str, str, tuple[int | None, int | None, int | None, int | None], int]:
                _ = self_ref
                if kw.get("sys_prompt_appended_out") is not None:
                    kw["sys_prompt_appended_out"][0] = True
                out = echo_outputs[echo_idx["n"]]
                echo_idx["n"] += 1
                return out, f"cid-{echo_idx['n']}", "gemini-4-hydrogen", (100, 0, 10, 0), 0

            cfg_agy = Config(
                refiner=RefinerConfig(provider="agy", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            ref_agy = AgyRefiner(cfg_agy, env=env, runtime_dir=rt)
            try:
                with (
                    patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=("fake-agy", "")),
                    patch.object(AgyRefiner, "_run_acp_session", new=_fake_acp),
                ):
                    for i in range(6):
                        r = ref_agy.refine(
                            "新正文",
                            session_key="echo-sess",
                            mode="agent",
                            recent_utterances=(recent if i < 4 else ()),
                        )
                        self.assertEqual(r.used_fallback, "asr_draft", f"echo case {i}")
                        self.assertEqual(r.text, "新正文", f"echo case {i}")
                        self.assertIsNone(r.inline_hotwords, f"echo case {i}")
                        # Polluted turn MUST NOT commit CID to thread state
                        st = ref_agy._threads.get(("echo-sess", "agent"))
                        self.assertEqual(st.conversation_id if st else "", "", f"echo case {i}")

                    r_ok = ref_agy.refine(
                        "说明一下 </recent_dictation> 和 #1 draft: 我的示例",
                        session_key="echo-sess",
                        mode="agent",
                        recent_utterances=(),
                    )
                    self.assertEqual(r_ok.used_fallback, "")
                    self.assertEqual(r_ok.text, "说明一下 </recent_dictation> 和 #1 draft: 我的示例")
            finally:
                ref_agy.close()

    def test_agy_general_global_commits_cid_when_only_recent_dropped_near_175kb(self) -> None:
        # Medium 9: When general_history.scope="global" cold prompt exceeds 175 KB ONLY because of
        # dynamic <recent_dictation>, dropping <recent_dictation> keeps static <personal_dictation_log>
        # intact (static_trimmed=False), commits CID for warm resume, AND clears turn grounding.
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = _env_for_home(Path(td))
            cfg = Config(
                refiner=RefinerConfig(
                    provider="agy",
                    max_retries=1,
                    general_history=GeneralHistoryConfig(enabled=True, scope="global", persist="off"),
                ),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            recent = (
                RecentUtterance(draft="用派托吃跑训练", final="用派托吃跑训练。", timestamp=1.0, mode="general", scope_key="s"),
            )
            sys_p = resolve_refiner_prompt(cfg, mode="general", has_personal_history=True)
            recent_suffix, _ = build_inline_hotwords_turn_suffix(recent_utterances=recent)
            draft_1 = "把刚才那个词加进词库"
            fin_1 = build_final_refiner_block(
                draft_1, inline_hotwords_suffix=recent_suffix, inline_commands=True
            )
            # Size static personal_dictation_log so full prompt with recent > 175KB, without recent <= 175KB
            sample_wrapped = format_personal_dictation_chunk("X")
            wrap_overhead = len(sample_wrapped.encode("utf-8")) - 1
            overhead = (
                len(f"[avi-refiner]\n{sys_p}\n\n".encode("utf-8"))
                + len(fin_1.encode("utf-8"))
                + wrap_overhead
                + 2  # "\n\n" between hist block and final block
            )
            body_len = _AGY_MAX_PROMPT_BYTES - overhead + 40
            raw_hist = f"[12-19 10:00 WeChat] {'h' * (body_len - 21)}"
            hist_blk = format_personal_dictation_chunk(raw_hist)

            acp_calls: list[dict[str, Any]] = []

            def _fake_acp(
                self_ref: AgyRefiner, **kw: Any
            ) -> tuple[str, str, str, tuple[int | None, int | None, int | None, int | None], int]:
                _ = self_ref
                acp_calls.append(dict(kw))
                if kw.get("sys_prompt_appended_out") is not None:
                    kw["sys_prompt_appended_out"][0] = True
                if len(acp_calls) == 1:
                    # Attempt to use alias from dropped <recent_dictation> alongside a valid body:
                    # ungrounded op is rejected while non-empty body avoids draft_backfilled so CID commits.
                    return (
                        "把刚才那个词加进词库。\n"
                        + _ops_tag({"op": "add_alias", "term": "PyTorch", "alias": "派托吃"}),
                        "cid-global-1",
                        "gemini-4-hydrogen",
                        (1000, 0, 20, 0),
                        0,
                    )
                if len(acp_calls) == 2:
                    return "第二轮热续聊", "cid-global-1", "gemini-4-hydrogen", (200, 180, 10, 0), 0
                if len(acp_calls) == 3:
                    return (
                        _ops_tag({"op": "add_alias", "term": "PyTorch", "alias": "派托吃"}),
                        "cid-global-backfill",
                        "gemini-4-hydrogen",
                        (1000, 0, 20, 0),
                        0,
                    )
                return (
                    "超长静态历史精修正文",
                    "cid-global-headcut",
                    "gemini-4-hydrogen",
                    (1000, 0, 20, 0),
                    0,
                )

            ref = AgyRefiner(cfg, env=env, runtime_dir=rt)
            try:
                with (
                    patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=("fake-agy", "")),
                    patch.object(AgyRefiner, "_run_acp_session", new=_fake_acp),
                ):
                    r1 = ref.refine(
                        draft_1,
                        mode="general",
                        general_history=(raw_hist,),
                        recent_utterances=recent,
                    )
                    # Turn 1 dropped <recent_dictation> only -> static history intact -> CID committed!
                    self.assertNotIn('<recent_dictation read_only="true">', acp_calls[0]["prompt_text"])
                    self.assertIn(hist_blk, acp_calls[0]["prompt_text"])
                    self.assertEqual(r1.text, "把刚才那个词加进词库。")
                    self.assertFalse(r1.draft_backfilled)
                    assert r1.inline_hotwords is not None
                    self.assertEqual(r1.inline_hotwords.ops, ())
                    self.assertTrue(any("ungrounded alias" in s for s in r1.inline_hotwords.rejected_reasons))
                    st = ref._threads.get(("avi-general:global", "general"))
                    self.assertIsNotNone(st)
                    assert st is not None
                    self.assertEqual(st.conversation_id, "cid-global-1")

                    # Turn 2 resumes warm on cid-global-1!
                    r2 = ref.refine(
                        "第二轮",
                        mode="general",
                        general_history=(raw_hist,),
                    )
                    self.assertEqual(r2.text, "第二轮热续聊")
                    self.assertEqual(acp_calls[1]["conversation_id"], "cid-global-1")

                    # Contrast 1: when empty body + rejected op triggers draft_backfilled=True,
                    # CID MUST NOT be committed (aligned with CodexCliRefiner).
                    ref._threads.clear()
                    r_bf = ref.refine(
                        draft_1,
                        mode="general",
                        general_history=(raw_hist,),
                        recent_utterances=recent,
                    )
                    self.assertEqual(r_bf.text, draft_1)
                    self.assertTrue(r_bf.draft_backfilled)
                    st_bf = ref._threads.get(("avi-general:global", "general"))
                    self.assertEqual(st_bf.conversation_id if st_bf else "", "")

                    # Contrast 2: when static history itself is head-cut (>175KB even without recent),
                    # CID MUST NOT be committed even when the model returns a normal non-empty body
                    # (draft_backfilled=False).
                    oversized_raw = f"[12-19 10:00 WeChat] {'h' * (_AGY_MAX_PROMPT_BYTES + 2000)}"
                    ref._threads.clear()
                    r_cut = ref.refine(
                        "超长静态历史",
                        mode="general",
                        general_history=(oversized_raw,),
                        recent_utterances=recent,
                    )
                    self.assertEqual(r_cut.text, "超长静态历史精修正文")
                    self.assertFalse(r_cut.draft_backfilled)
                    st_cut = ref._threads.get(("avi-general:global", "general"))
                    self.assertEqual(st_cut.conversation_id if st_cut else "", "")
            finally:
                ref.close()

    def test_r3_anti_last_five_channel_inline_vs_disabled_parity_echo_and_anti_comp_order(self) -> None:
        # 1. Fixed SHA-256 baseline locks, angle-bracket prohibition on inline reminders, & echo guard
        def _sha256(s: str) -> str:
            return hashlib.sha256(s.encode("utf-8")).hexdigest()

        self.assertEqual(
            _sha256(_AGY_AGENT_MD_CONTENT),
            "0b7bf18b869cf11363a5f20d8ef4134c0055030eb77ab56fdc3436e1cf6aabf9",
        )
        self.assertEqual(
            _sha256(prompts.REFINER_SYSTEM_PROMPT),
            "b2ba0ebfbe9e955825307daea13803c8309a6ecc75c8159a097cf56b6039f9d8",
        )
        self.assertEqual(
            _sha256(prompts.REFINER_GENERAL_SYSTEM_PROMPT),
            "a7d14f172d88d1a4c775abe8853012d9feebea75b7daeb0f048aeb08b85039df",
        )
        self.assertEqual(
            _sha256(prompts.REFINER_TASK_REMINDER),
            "ac0404b993444d8ffc275e615bf275d38be32675b193d8d1d72d6675e30e84a9",
        )
        self.assertEqual(
            _sha256(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER),
            "40221681d220a739add0f728ef265f1a95a506f6a4e3b1d0b14303560920f6aa",
        )
        self.assertEqual(
            _sha256(_CODEX_BASE_OVERRIDE),
            "496104eb2cbde68a710c95dbf71309879c0fabc39d92b56665cf6496d4dadc94",
        )
        self.assertEqual(
            _sha256(_CODEX_DEVELOPER_OVERRIDE),
            "9743e207b639c35e38d746e2a4f3111f4007495c44cfe18d13c9fa8fb43a6903",
        )
        for rem in (
            prompts.REFINER_TASK_REMINDER_INLINE,
            prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE,
        ):
            self.assertNotIn("<avi_hotword_ops", rem)
            self.assertIn("avi_hotword_ops block", rem)
            self.assertTrue(_is_protocol_block_echo(rem, "普通口述"))
        self.assertNotIn("avi_hotword_ops", _AGY_AGENT_MD_CONTENT)
        self.assertNotIn("<personal_hotword_command_exception>", _AGY_AGENT_MD_CONTENT)

        self.assertTrue(
            _is_protocol_block_echo(
                "回显 <personal_hotword_command_exception> 片段",
                "普通口述",
                check_inline_ops=True,
            )
        )
        self.assertTrue(
            _is_protocol_block_echo(
                "闭合 </personal_hotword_command_exception> 片段",
                "普通口述",
                check_inline_ops=False,
            )
        )
        self.assertFalse(
            _is_protocol_block_echo(
                "说明 <personal_hotword_command_exception> 的用途",
                "说明 <personal_hotword_command_exception> 的用途",
                check_inline_ops=True,
            )
        )

        # 2. Explicit inline_commands flag drives reminder selection (NEVER inferred from inline_hotwords_suffix)
        recent_suffix = '\n<recent_dictation read_only="true">\n#1 draft: 旧草稿\n</recent_dictation>'
        cfg_any = Config(hotwords=HotwordsConfig(inline_commands=True))
        for mode in ("agent", "general"):
            _, fin_on_no_suffix = build_refiner_request_blocks(
                cfg_any, "测试草稿", mode=mode, inline_hotwords_suffix="", inline_commands=True
            )
            _, fin_off_with_suffix = build_refiner_request_blocks(
                cfg_any,
                "测试草稿",
                mode=mode,
                inline_hotwords_suffix=recent_suffix,
                inline_commands=False,
            )
            self.assertTrue(fin_on_no_suffix.endswith(prompts.REFINER_TASK_REMINDER_INLINE))
            self.assertNotIn(prompts.REFINER_TASK_REMINDER, fin_on_no_suffix)
            self.assertIn(prompts.REFINER_TASK_REMINDER, fin_off_with_suffix)
            self.assertNotIn(prompts.REFINER_TASK_REMINDER_INLINE, fin_off_with_suffix)

        # 3. AGY dual-source _agy_replace_task_reminder & _agy_final_block_candidates degradation preservation
        fin_inline_bare = build_final_refiner_block(
            "a" * 420,
            git_context="M src/app.py",
            recalled_vocabulary="Tailwind, Nuxt UI",
            inline_commands=True,
        )
        fin_inline_recent = build_final_refiner_block(
            "a" * 420,
            git_context="M src/app.py",
            recalled_vocabulary="Tailwind, Nuxt UI",
            inline_hotwords_suffix=recent_suffix,
            inline_commands=True,
        )
        self.assertEqual(
            _agy_replace_task_reminder(fin_inline_bare, prompts.REFINER_TASK_REMINDER_INLINE),
            fin_inline_bare,
        )
        self.assertEqual(
            _agy_replace_task_reminder(fin_inline_recent, prompts.REFINER_TASK_REMINDER_INLINE),
            fin_inline_recent,
        )
        upgraded_bare = _agy_replace_task_reminder(
            fin_inline_bare, prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE
        )
        self.assertTrue(upgraded_bare.endswith(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE))
        self.assertNotIn(prompts.REFINER_TASK_REMINDER_INLINE, upgraded_bare)
        upgraded_recent = _agy_replace_task_reminder(
            fin_inline_recent, prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE
        )
        self.assertIn(prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE, upgraded_recent)
        self.assertTrue(upgraded_recent.endswith(recent_suffix))
        downgraded_bare = _agy_replace_task_reminder(fin_inline_bare, prompts.REFINER_TASK_REMINDER)
        self.assertTrue(downgraded_bare.endswith(prompts.REFINER_TASK_REMINDER))
        for target_rem in (
            prompts.REFINER_TASK_REMINDER_INLINE,
            prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE,
        ):
            cands = _agy_final_block_candidates(
                fin_inline_recent,
                "a" * 420,
                recalled_vocabulary="Tailwind, Nuxt UI",
                task_reminder=target_rem,
                inline_hotwords_suffix=recent_suffix,
            )
            self.assertEqual(len(cands), 4)
            self.assertIn(target_rem, cands[0])
            self.assertTrue(cands[0].endswith(recent_suffix))
            for deg_cand in cands[1:]:
                self.assertTrue(deg_cand.endswith(target_rem))
                self.assertNotIn(prompts.REFINER_TASK_REMINDER, deg_cand)

        # 4. All 5 Stage 2 channels: inline_commands=False exact static-baseline parity vs inline_commands=True
        #    + GPT_ANTI_COMPRESSION_ADDENDUM stays AFTER INLINE_HOTWORDS_SYSTEM_ADDENDUM on GPT channels.
        expected_sys_agent_off = f"{prompts.REFINER_SYSTEM_PROMPT.strip()}{prompts.CODEX_NO_TOOLS_NOTE}"
        expected_sys_agent_on = f"{expected_sys_agent_off}{prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM}"
        expected_sys_general_off = (
            f"{prompts.REFINER_GENERAL_SYSTEM_PROMPT.strip()}{prompts.CODEX_NO_TOOLS_NOTE}"
        )
        expected_sys_general_on = f"{expected_sys_general_off}{prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM}"
        expected_final_off = (
            f"<asr_draft_to_clean>\n普通测试句\n</asr_draft_to_clean>\n{prompts.REFINER_TASK_REMINDER}"
        )
        expected_final_on = (
            f"<asr_draft_to_clean>\n普通测试句\n</asr_draft_to_clean>\n{prompts.REFINER_TASK_REMINDER_INLINE}"
        )

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            env = _env_for_home(td_path)
            long_draft = "长独白测试内容" * 60  # 420 chars (triggers AGY Gate B)

            # 4a. OpenAIResponsesRefiner
            resp_bodies: list[dict[str, Any]] = []
            for inline_flag in (False, True):
                cfg_r = Config(
                    refiner=RefinerConfig(provider="openai", api="responses"),
                    hotwords=HotwordsConfig(inline_commands=inline_flag),
                )
                r = OpenAIResponsesRefiner(
                    cfg_r,
                    env=env,
                    transport=lambda req: (
                        resp_bodies.append(json.loads(req.body.decode("utf-8"))) or _sse_resp("精修结果")
                    ),
                )
                try:
                    self.assertEqual(r.refine("普通测试句", mode="agent").text, "精修结果")
                finally:
                    r.close()
            resp_off, resp_on = resp_bodies
            self.assertEqual(
                resp_off["instructions"],
                f"{expected_sys_agent_off}{prompts.GPT_ANTI_COMPRESSION_ADDENDUM}",
            )
            self.assertEqual(resp_off["input"][-1]["content"][0]["text"], expected_final_off)
            self.assertEqual(
                resp_on["instructions"],
                f"{expected_sys_agent_on}{prompts.GPT_ANTI_COMPRESSION_ADDENDUM}",
            )
            self.assertEqual(resp_on["input"][-1]["content"][0]["text"], expected_final_on)
            self.assertLess(
                resp_on["instructions"].index("<personal_hotword_command_exception>"),
                resp_on["instructions"].index("Long-monologue fidelity"),
            )

            # 4b. OpenAICompatibleRefiner (Chat Completions / OpenRouter / DeepSeek / etc.)
            chat_bodies: list[dict[str, Any]] = []
            for inline_flag in (False, True):
                cfg_c = Config(
                    refiner=RefinerConfig(
                        provider="openai-compatible", base_url="http://127.0.0.1:8080/v1", model="local"
                    ),
                    hotwords=HotwordsConfig(inline_commands=inline_flag),
                )
                r_c = OpenAICompatibleRefiner(
                    cfg_c,
                    env={},
                    transport=lambda req: (
                        chat_bodies.append(json.loads(req.body.decode("utf-8")))
                        or _json_resp({"choices": [{"message": {"content": "精修结果"}}]})
                    ),
                )
                try:
                    self.assertEqual(r_c.refine("普通测试句", mode="agent").text, "精修结果")
                finally:
                    r_c.close()
            chat_off, chat_on = chat_bodies
            self.assertEqual(chat_off["messages"][0]["content"], expected_sys_agent_off)
            self.assertEqual(chat_off["messages"][1]["content"], expected_final_off)
            self.assertEqual(chat_on["messages"][0]["content"], expected_sys_agent_on)
            self.assertEqual(chat_on["messages"][1]["content"], expected_final_on)

            # 4c. GeminiRefiner
            gem_bodies: list[dict[str, Any]] = []
            for inline_flag in (False, True):
                cfg_g = Config(
                    refiner=RefinerConfig(provider="gemini"),
                    hotwords=HotwordsConfig(inline_commands=inline_flag),
                )
                r_g = GeminiRefiner(
                    cfg_g,
                    resolve_credentials(cfg_g, env),
                    env=env,
                    transport=lambda req: (
                        gem_bodies.append(json.loads(req.body.decode("utf-8")))
                        or _json_resp({"candidates": [{"content": {"parts": [{"text": "精修结果"}]}}]})
                    ),
                )
                try:
                    self.assertEqual(r_g.refine("普通测试句", mode="agent").text, "精修结果")
                finally:
                    r_g.close()
            gem_off, gem_on = gem_bodies
            self.assertEqual(gem_off["systemInstruction"]["parts"][0]["text"], expected_sys_agent_off)
            self.assertEqual(gem_off["contents"][0]["parts"][-1]["text"], expected_final_off)
            self.assertEqual(gem_on["systemInstruction"]["parts"][0]["text"], expected_sys_agent_on)
            self.assertEqual(gem_on["contents"][0]["parts"][-1]["text"], expected_final_on)

            # 4d. CodexCliRefiner
            codex_calls: list[dict[str, Any]] = []

            def _cap_codex(
                self_ref: CodexCliRefiner, **kw: Any
            ) -> tuple[str, str, int, str, str, tuple[int | None, int | None, int | None, int | None], int | None, int, str]:
                _ = self_ref
                built = kw["turn_text_builder"](1, "gpt-6.1-terra", "low")
                rec = dict(kw)
                rec["turn_text"] = built[2]
                codex_calls.append(rec)
                return ("精修结果", "thr-r3", 1, "gpt-6.1-terra", "low", (100, 0, 10, 0), 100, 1, "plus")

            for inline_flag in (False, True):
                cfg_x = Config(
                    refiner=RefinerConfig(provider="codex-cli"),
                    hotwords=HotwordsConfig(inline_commands=inline_flag),
                )
                r_x = CodexCliRefiner(cfg_x, env=env, runtime_dir=td_path / f"rt_codex_{inline_flag}")
                try:
                    with (
                        patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=("fake-codex", "")),
                        patch.object(CodexCliRefiner, "_run_app_server_session", new=_cap_codex),
                    ):
                        self.assertEqual(r_x.refine("普通测试句", mode="agent").text, "精修结果")
                finally:
                    r_x.close()
            cx_off, cx_on = codex_calls
            self.assertEqual(cx_off["developer_instructions"], _CODEX_DEVELOPER_OVERRIDE)
            self.assertEqual(
                cx_off["base_instructions"],
                f"{expected_sys_agent_off}{prompts.GPT_ANTI_COMPRESSION_ADDENDUM}{_CODEX_BASE_OVERRIDE}",
            )
            self.assertEqual(cx_off["turn_text"], expected_final_off)
            self.assertEqual(cx_on["developer_instructions"], _CODEX_DEVELOPER_OVERRIDE_INLINE)
            self.assertEqual(
                cx_on["base_instructions"],
                f"{expected_sys_agent_on}{prompts.GPT_ANTI_COMPRESSION_ADDENDUM}{_CODEX_BASE_OVERRIDE_INLINE}",
            )
            self.assertIn(
                "requests a personal dictionary update under the criteria in <personal_hotword_command_exception>",
                _CODEX_BASE_OVERRIDE_INLINE,
            )
            self.assertIn(
                "requests a personal dictionary update under the criteria in <personal_hotword_command_exception>",
                _CODEX_DEVELOPER_OVERRIDE_INLINE,
            )
            self.assertEqual(cx_on["turn_text"], expected_final_on)
            self.assertLess(
                cx_on["base_instructions"].index("<personal_hotword_command_exception>"),
                cx_on["base_instructions"].index("Long-monologue fidelity"),
            )
            self.assertLess(
                cx_on["base_instructions"].index("Long-monologue fidelity"),
                cx_on["base_instructions"].index("CRITICAL OVERRIDE"),
            )

            # 4e. AgyRefiner real mock ACP lifecycle across native (systemPrompt.append=True) &
            #     legacy fallback (systemPrompt.append=False) x inline_commands=(False, True)
            for sys_append_cap in (True, False):
                for inline_flag in (False, True):
                    case_dir = td_path / f"agy_acp_cap{int(sys_append_cap)}_inline{int(inline_flag)}"
                    case_dir.mkdir()
                    rt_agy = case_dir / "runtime"
                    fake_agy = _make_fake_agy(case_dir)
                    log_file = case_dir / "agy.jsonl"
                    state_file = case_dir / "agy_state.json"
                    agy_env = _python_child_base_env(
                        {
                            "HOME": str(case_dir),
                            "USERPROFILE": str(case_dir),
                            "AGY_BIN": str(fake_agy),
                            "AGY_TEST_LOG": str(log_file),
                            "AGY_TEST_STATE": str(state_file),
                            "AGY_TEST_SCENARIO": "normal",
                        }
                    )
                    if sys_append_cap:
                        agy_env["AGY_TEST_SYS_PROMPT_APPEND"] = "1"
                    cfg_a = Config(
                        refiner=RefinerConfig(provider="agy", include_git_status=False),
                        hotwords=HotwordsConfig(inline_commands=inline_flag),
                    )
                    r_a = AgyRefiner(cfg_a, env=agy_env, runtime_dir=rt_agy)
                    try:
                        # Turn 1: cold short agent
                        self.assertEqual(r_a.refine("短句", session_key="s-agy", mode="agent").used_fallback, "")
                        # Turn 2: warm long agent (Gate B only when sys_append_cap=True)
                        self.assertEqual(r_a.refine(long_draft, session_key="s-agy", mode="agent").used_fallback, "")
                        # Turn 3: cold long agent (Gate B cold_task_reminder inside _run_acp_session)
                        self.assertEqual(
                            r_a.refine(long_draft, session_key="s-agy-cold", mode="agent").used_fallback, ""
                        )
                        # Turn 4: stateless general long (never Gate B)
                        self.assertEqual(r_a.refine(long_draft, mode="general").used_fallback, "")
                    finally:
                        r_a.close()

                    rpcs = [e for e in _read_jsonl(log_file) if e.get("event") == "rpc"]
                    new_calls = [e["params"] for e in rpcs if e["method"] == "session/new"]
                    prompt_calls = [
                        e["params"]["prompt"][0]["text"] for e in rpcs if e["method"] == "session/prompt"
                    ]
                    self.assertEqual(len(new_calls), 3)
                    self.assertEqual(len(prompt_calls), 4)

                    exp_agent_sys = expected_sys_agent_on if inline_flag else expected_sys_agent_off
                    exp_gen_sys = expected_sys_general_on if inline_flag else expected_sys_general_off
                    exp_std_rem = (
                        prompts.REFINER_TASK_REMINDER_INLINE if inline_flag else prompts.REFINER_TASK_REMINDER
                    )
                    exp_fid_rem = (
                        prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE
                        if inline_flag
                        else prompts.AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER
                    )
                    exp_short_blk = f"<asr_draft_to_clean>\n短句\n</asr_draft_to_clean>\n{exp_std_rem}"
                    exp_long_std_blk = f"<asr_draft_to_clean>\n{long_draft}\n</asr_draft_to_clean>\n{exp_std_rem}"
                    exp_long_fid_blk = f"<asr_draft_to_clean>\n{long_draft}\n</asr_draft_to_clean>\n{exp_fid_rem}"

                    p_cold_s, p_warm_l, p_cold_l, p_gen_l = prompt_calls
                    if sys_append_cap:
                        self.assertEqual(
                            new_calls[0]["_meta"]["antigravity"]["systemPrompt"]["append"], exp_agent_sys
                        )
                        self.assertEqual(
                            new_calls[1]["_meta"]["antigravity"]["systemPrompt"]["append"], exp_agent_sys
                        )
                        self.assertEqual(
                            new_calls[2]["_meta"]["antigravity"]["systemPrompt"]["append"], exp_gen_sys
                        )
                        self.assertEqual(p_cold_s, f"{_AGY_PROMPT_PREFIX}{exp_short_blk}")
                        self.assertEqual(p_warm_l, f"{_AGY_PROMPT_PREFIX}{exp_long_fid_blk}")
                        self.assertEqual(p_cold_l, f"{_AGY_PROMPT_PREFIX}{exp_long_fid_blk}")
                        self.assertEqual(p_gen_l, f"{_AGY_PROMPT_PREFIX}{exp_long_std_blk}")
                    else:
                        for nc in new_calls:
                            self.assertNotIn("_meta", nc)
                        self.assertEqual(p_cold_s, f"{_AGY_PROMPT_PREFIX}{exp_agent_sys}\n\n{exp_short_blk}")
                        self.assertEqual(p_warm_l, f"{_AGY_PROMPT_PREFIX}{exp_long_std_blk}")
                        self.assertEqual(p_cold_l, f"{_AGY_PROMPT_PREFIX}{exp_agent_sys}\n\n{exp_long_std_blk}")
                        self.assertEqual(p_gen_l, f"{_AGY_PROMPT_PREFIX}{exp_gen_sys}\n\n{exp_long_std_blk}")

    def test_raw_inline_protocol_anchor_echo_intercepted_before_parse_and_clean(self) -> None:
        # M1 regression 1: <personal_hotword_command_exception> inside <vocabulary_hints> accompanied by
        # valid <avi_hotword_ops> MUST be intercepted on raw out_txt with zero ops retained (even when
        # _clean_model_out would otherwise strip <vocabulary_hints>).
        with tempfile.TemporaryDirectory() as td:
            env = _env_for_home(Path(td))
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            mixed_vocab_echo = (
                '正文\n<vocabulary_hints read_only="true"><personal_hotword_command_exception></vocabulary_hints>\n'
                + _ops_tag({"op": "add_term", "term": "KestrelDB"})
            )
            truncated_addendum_echo = prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM.split("</avi_hotword_ops>")[0]
            uppercase_close_echo = "正文 </PERSONAL_HOTWORD_COMMAND_EXCEPTION>"
            literal_draft = "请保留 <personal_hotword_command_exception> 示例"
            responses = [
                mixed_vocab_echo,
                truncated_addendum_echo,
                uppercase_close_echo,
                literal_draft,
            ]
            req_count = {"n": 0}

            def _tx(_req: HttpRequest) -> HttpResponse:
                out = responses[req_count["n"]]
                req_count["n"] += 1
                return _sse_resp(out)

            ref = OpenAIResponsesRefiner(cfg, env=env, transport=_tx)
            try:
                r_vocab = ref.refine("正常口述", mode="agent", vocabulary_hints="KestrelDB")
                self.assertEqual(r_vocab.used_fallback, "asr_draft")
                self.assertEqual(r_vocab.text, "正常口述")
                self.assertFalse(r_vocab.draft_backfilled)
                self.assertIsNone(r_vocab.inline_hotwords)
                self.assertEqual(r_vocab.retries, 0)
                self.assertEqual(req_count["n"], 1)

                r_trunc = ref.refine("正常口述", mode="agent", vocabulary_hints="KestrelDB")
                self.assertEqual(r_trunc.used_fallback, "asr_draft")
                self.assertEqual(r_trunc.text, "正常口述")
                self.assertFalse(r_trunc.draft_backfilled)
                self.assertIsNone(r_trunc.inline_hotwords)
                self.assertEqual(r_trunc.retries, 0)
                self.assertEqual(req_count["n"], 2)

                r_upper = ref.refine("正常口述", mode="agent")
                self.assertEqual(r_upper.used_fallback, "asr_draft")
                self.assertEqual(r_upper.text, "正常口述")
                self.assertFalse(r_upper.draft_backfilled)
                self.assertIsNone(r_upper.inline_hotwords)
                self.assertEqual(req_count["n"], 3)

                # Literal exemption: draft itself mentions the anchor -> allowed through normally
                r_lit = ref.refine(literal_draft, mode="agent")
                self.assertEqual(r_lit.used_fallback, "")
                self.assertEqual(r_lit.text, literal_draft)
                self.assertFalse(r_lit.draft_backfilled)
                self.assertIsNone(r_lit.inline_hotwords)
                self.assertEqual(req_count["n"], 4)
            finally:
                ref.close()

        # M1 regression 2 (stateful AgyRefiner): truncated INLINE_HOTWORDS_SYSTEM_ADDENDUM echo
        # MUST fail closed (used_fallback="asr_draft", draft_backfilled=False) and NEVER commit
        # the polluted CID for reuse on the next turn.
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = _env_for_home(Path(td))
            truncated_addendum = prompts.INLINE_HOTWORDS_SYSTEM_ADDENDUM.split("</avi_hotword_ops>")[0]
            agy_outputs = [truncated_addendum, "下一轮干净输出"]
            acp_calls: list[dict[str, Any]] = []

            def _fake_acp(
                self_ref: AgyRefiner, **kw: Any
            ) -> tuple[str, str, str, tuple[int | None, int | None, int | None, int | None], int]:
                _ = self_ref
                acp_calls.append(dict(kw))
                if kw.get("sys_prompt_appended_out") is not None:
                    kw["sys_prompt_appended_out"][0] = True
                idx = len(acp_calls) - 1
                return agy_outputs[idx], f"cid-trunc-{idx + 1}", "gemini-helium", (100, 0, 10, 0), 0

            cfg_agy = Config(
                refiner=RefinerConfig(provider="agy", max_retries=2, include_git_status=False),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            ref_agy = AgyRefiner(cfg_agy, env=env, runtime_dir=rt)
            try:
                with (
                    patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=("fake-agy", "")),
                    patch.object(AgyRefiner, "_run_acp_session", new=_fake_acp),
                ):
                    r1 = ref_agy.refine("第一轮口述", session_key="agy-trunc-sess", mode="agent")
                    self.assertEqual(r1.used_fallback, "asr_draft")
                    self.assertEqual(r1.text, "第一轮口述")
                    self.assertFalse(r1.draft_backfilled)
                    self.assertIsNone(r1.inline_hotwords)
                    self.assertEqual(r1.retries, 0)
                    st = ref_agy._threads.get(("agy-trunc-sess", "agent"))
                    self.assertEqual(st.conversation_id if st else "", "")

                    r2 = ref_agy.refine("第二轮口述", session_key="agy-trunc-sess", mode="agent")
                    self.assertEqual(r2.used_fallback, "")
                    self.assertEqual(r2.text, "下一轮干净输出")
                    # Turn 2 MUST start cold (empty conversation_id), NEVER resuming polluted cid-trunc-1
                    self.assertEqual(acp_calls[1].get("conversation_id", ""), "")
            finally:
                ref_agy.close()


class TestDaemonAndCliEndToEnd(unittest.TestCase):
    """End-to-end daemon, pipeline, CLI once/dry_run, anaphora buffer, and zero-leak privacy tests."""

    def _make_responses_refiner(
        self,
        cfg: Config,
        env: dict[str, str],
        responder,
    ) -> OpenAIResponsesRefiner:
        def _tx(req: HttpRequest) -> HttpResponse:
            body = json.loads(req.body.decode("utf-8"))
            return _sse_resp(responder(body))

        return OpenAIResponsesRefiner(cfg, env=env, transport=_tx)

    def test_daemon_pure_command_mixed_failure_and_zero_privacy_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)

            # Pre-seed personal.txt with a pinned term to also verify protected skip
            hw_dir = app_dir / "hotwords"
            hw_dir.mkdir(parents=True, exist_ok=True)
            personal = hw_dir / "personal.txt"
            personal.write_text("!PinnedSecretTerm\n", encoding="utf-8")

            cfg = Config(
                refiner=RefinerConfig(
                    provider="openai",
                    api="responses",
                    max_retries=2,
                    general_history=GeneralHistoryConfig(enabled=True, scope="global", persist="always"),
                ),
                hotwords=HotwordsConfig(inline_commands=True),
                archive=ArchiveConfig(save_transcripts=True, save_audio=True),
                ui=UiConfig(language="zh"),
            )
            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
            plat = _ScriptedPlatform(win)

            drafts = [
                # 1. Pure command: add new term + alias
                "把卡夫卡识别成 SecretTermAlpha 加进热词库",
                # 2. Malformed JSON with empty body -> anti-swallow backfills and pastes asr_draft (no failure toast)
                "把坏指令删掉热词库",
                # 3. Pure command: protected pinned term -> skipped, must NOT paste
                "把 PinnedSecretTerm 从热词库删掉",
                # 4. Mixed utterance: paste clean body + update personal.txt + general_history + toast
                "帮我发个消息说明天开会，顺便把 MixedTermBeta 加到热词库",
                # 5. Pure command with simulated write OSError -> must NOT paste, daemon stays healthy
                "把 WriteFailTerm 加到热词库",
            ]
            asr = _SeqAsr(drafts)

            turn_idx = {"n": 0}

            def _responder(body: dict[str, Any]) -> str:
                i = turn_idx["n"]
                turn_idx["n"] += 1
                _ = body
                if i == 0:
                    return _ops_tag({"op": "add_alias", "term": "SecretTermAlpha", "alias": "卡夫卡"})
                if i == 1:
                    return "<avi_hotword_ops>{not valid json</avi_hotword_ops>"
                if i == 2:
                    return _ops_tag({"op": "remove_term", "term": "PinnedSecretTerm"})
                if i == 3:
                    return "帮我发个消息说明天开会。\n" + _ops_tag({"op": "add_term", "term": "MixedTermBeta"})
                return _ops_tag({"op": "add_term", "term": "WriteFailTerm"})

            now_box = [1000.0]
            ref = self._make_responses_refiner(cfg, env, _responder)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=asr,
                refiner=ref,
                runtime_dir=rt_dir,
                clock_fn=lambda: now_box[0],
            )
            wav = _make_voiced_wav()
            wechat_scope = f"app:{normalize_app_bucket_id(process=win.process, bundle_id=win.bundle_id)}|hwnd:{win.hwnd}|title:{win.title}"
            # Isolate real ffmpeg subprocess transcoding to keep this contract test deterministic
            # while still exercising both save_audio=True (WAV fallback) and save_transcripts=True.
            ffmpeg_patch = patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value=None)
            ffmpeg_patch.start()
            try:
                # Turn 1: pure command success
                _run_daemon_turn(daemon, wav, seq_id=1, win=win)
                self.assertEqual(len(plat.deliver_calls), 0)
                self.assertEqual(plat.clipboard_touched, 0)
                self.assertEqual((daemon.last_result or {}).get("paste_reason"), "inline_command")
                self.assertEqual(turn_idx["n"], 1)  # Zero retries!
                # personal.txt updated atomically and hot-reloaded
                table = load_hotwords_table(None, env=env)
                entries_by_term = {e.term: e.aliases for e in table.entries}
                self.assertIn("SecretTermAlpha", entries_by_term)
                self.assertIn("卡夫卡", entries_by_term["SecretTermAlpha"])
                # Pure command MUST NOT write general_history, failed/, or recent_utterances;
                # with [archive] explicitly enabled it archives under the exact 16-field contract (final="").
                daemon.wait_pending_archives(timeout_sec=5.0)
                self.assertEqual(daemon._archive_threads, set())
                self.assertEqual(daemon._recent_utterances.query(mode="general", scope_key=wechat_scope), ())
                self.assertEqual(
                    daemon.general_history.snapshot(process=win.process, bundle_id=win.bundle_id), ()
                )
                tr_files = list((app_dir / "transcripts").glob("*.jsonl")) if (app_dir / "transcripts").exists() else []
                self.assertEqual(len(tr_files), 1)
                tr_rows = [json.loads(ln) for ln in tr_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(tr_rows), 1)
                self.assertEqual(len(tr_rows[0]), 16)
                self.assertEqual(tr_rows[0]["draft"], drafts[0])
                self.assertEqual(tr_rows[0]["final"], "")
                self.assertFalse(any((rt_dir / "failed").glob("*.wav")) if (rt_dir / "failed").exists() else False)
                # Toast emitted via layer="toast", clear_main=False, duration_ms=6000
                toasts_1 = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_1), 1)
                self.assertFalse(toasts_1[0].get("clear_main", True))
                self.assertEqual(toasts_1[0]["state"], "done")
                self.assertEqual(toasts_1[0].get("duration_ms"), 6000)
                self.assertIn("SecretTermAlpha", toasts_1[0]["text"])

                # Turn 2: malformed JSON with empty body -> anti-swallow backfills asr_draft instead of swallowing!
                _run_daemon_turn(daemon, wav, seq_id=2, win=win)
                self.assertEqual(len(plat.deliver_calls), 1)
                self.assertEqual(plat.deliver_calls[0]["text"], "把坏指令删掉热词库")
                self.assertEqual(turn_idx["n"], 2)
                toasts_2 = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_2), 1)

                # Turn 3: pure command remove pinned term -> protected skip (non-centered amber warning, never pastes)
                _run_daemon_turn(daemon, wav, seq_id=3, win=win)
                self.assertEqual(len(plat.deliver_calls), 1)
                self.assertIn("PinnedSecretTerm", personal.read_text(encoding="utf-8"))
                toasts_3 = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_3), 2)
                self.assertEqual(toasts_3[-1]["state"], "refiner_fallback")
                self.assertEqual(toasts_3[-1].get("duration_ms"), 6000)
                self.assertIn("受保护未删(!/#keep)：PinnedSecretTerm", toasts_3[-1]["text"])

                # Turn 4: mixed utterance -> pastes clean body ONLY, writes general_history & personal.txt, emits toast
                _run_daemon_turn(daemon, wav, seq_id=4, win=win)
                self.assertEqual(len(plat.deliver_calls), 2)
                self.assertEqual(plat.deliver_calls[1]["text"], "帮我发个消息说明天开会。")
                self.assertNotIn("<avi_hotword_ops>", plat.deliver_calls[1]["text"])
                self.assertIn("MixedTermBeta", personal.read_text(encoding="utf-8"))
                # general_history recorded clean body without tag or command clause
                gh_chunks = daemon.general_history.snapshot(process=win.process, bundle_id=win.bundle_id)
                gh_text = "\n".join(gh_chunks)
                self.assertIn("帮我发个消息说明天开会。", gh_text)
                self.assertNotIn("avi_hotword_ops", gh_text)
                self.assertNotIn("MixedTermBeta", gh_text)
                # recent_utterances cleared stale turn 2 on MixedTermBeta write, then recorded clean turn 4 ONLY
                rec_buf = daemon._recent_utterances.query(mode="general", scope_key=wechat_scope)
                self.assertEqual(len(rec_buf), 1)
                self.assertEqual(rec_buf[0].final, "帮我发个消息说明天开会。")
                toasts_4 = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_4), 3)
                self.assertEqual(toasts_4[-1].get("duration_ms"), 6000)
                self.assertIn("MixedTermBeta", toasts_4[-1]["text"])

                # Turn 5: write OSError during pure_command -> never crashes, never pastes, error toast
                with patch(
                    "agent_voice_input.daemon_pipeline.apply_inline_hotword_ops",
                    side_effect=OSError("disk full"),
                ):
                    _run_daemon_turn(daemon, wav, seq_id=5, win=win)
                self.assertEqual(len(plat.deliver_calls), 2)
                toasts_5 = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_5), 4)
                self.assertEqual(toasts_5[-1]["state"], "error")
                self.assertEqual(toasts_5[-1].get("duration_ms"), 6000)
                self.assertIn("热词更新失败", toasts_5[-1]["text"])

                # Strict Privacy / Redaction audit on diag.jsonl, status, and last_result
                status_payload = daemon.handle_control({"cmd": "status"})
                diag_path = rt_dir / "diag.jsonl"
                diag_raw = diag_path.read_text(encoding="utf-8")
                diag_rows = [json.loads(line) for line in diag_raw.splitlines() if line.strip()]
                self.assertGreaterEqual(len(diag_rows), 5)

                # Safe enums & counts ARE present; inline_hotword_reasons is sparse and whitelisted
                self.assertEqual(diag_rows[0]["inline_hotwords_kind"], "pure_command")
                self.assertEqual(diag_rows[0]["inline_hotwords_ops"], 1)
                self.assertEqual(diag_rows[0]["inline_hotwords_changed"], 1)
                self.assertEqual(diag_rows[0]["paste_reason"], "inline_command")
                self.assertNotIn("inline_hotword_reasons", diag_rows[0])
                self.assertEqual(diag_rows[1].get("inline_hotword_reasons"), ["invalid_json"])
                self.assertEqual(diag_rows[2].get("inline_hotword_reasons"), ["protected"])
                self.assertEqual(diag_rows[3]["inline_hotwords_kind"], "mixed")
                self.assertEqual(diag_rows[3]["inline_hotwords_changed"], 1)
                self.assertNotIn("inline_hotword_reasons", diag_rows[3])
                self.assertTrue(diag_rows[4].get("inline_hotwords_error"))
                self.assertEqual(diag_rows[4].get("inline_hotword_reasons"), ["write_error"])

                # ZERO hotword terms, aliases, raw drafts, or toast copy leak anywhere
                combined_audit = "\n".join(
                    [
                        diag_raw,
                        json.dumps(status_payload, ensure_ascii=False),
                        json.dumps(daemon.last_result or {}, ensure_ascii=False),
                    ]
                )
                for forbidden in (
                    "SecretTermAlpha",
                    "卡夫卡",
                    "PinnedSecretTerm",
                    "MixedTermBeta",
                    "WriteFailTerm",
                    "帮我发个消息",
                    "已加入热词",
                    "受保护未删",
                    "热词更新失败",
                    "disk full",
                ):
                    self.assertNotIn(forbidden, combined_audit, f"privacy leak of {forbidden!r}")
            finally:
                try:
                    daemon.wait_pending_archives(timeout_sec=5.0)
                    daemon.stop()
                    ref.close()
                finally:
                    ffmpeg_patch.stop()

    def test_cross_turn_anaphora_recent_buffer_scope_isolation_and_secret_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)

            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            win_a = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="A")
            win_b = ForegroundWindow(hwnd=2, process="Slack", bundle_id="com.tinyspeck.slackmacgap", title="B")
            plat = _ScriptedPlatform(win_a)

            drafts = [
                # Turn 1 (app A): normal dictation mentioning ASR mishearing "派托吃"
                "我们明天用派托吃跑一下训练脚本",
                # Turn 2 (app A): contains secret -> MUST be skipped from RecentUtteranceBuffer
                "我的秘钥是 sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
                # Turn 3 (app B): English cross-turn command in DIFFERENT app -> MUST NOT see app A's recent dictation!
                "the last one was wrong, it is PyTorch, add it to hotwords",
                # Turn 4 (app A): English cross-turn command in SAME app -> MUST receive <recent_dictation> & ground "派托吃"
                "the last one was wrong, it is PyTorch, add it to hotwords",
            ]
            seen_user_blocks: list[str] = []

            def _responder(body: dict[str, Any]) -> str:
                utxt = body["input"][-1]["content"][0]["text"]
                seen_user_blocks.append(utxt)
                if len(seen_user_blocks) == 1:
                    return "我们明天用派托吃跑一下训练脚本。"
                if len(seen_user_blocks) == 2:
                    return "我的秘钥是 sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234。"
                # Turns 3 & 4 both emit add_alias PyTorch <- "派托吃"
                return _ops_tag({"op": "add_alias", "term": "PyTorch", "alias": "派托吃"})

            ref = self._make_responses_refiner(cfg, env, _responder)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(drafts),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            wav = _make_voiced_wav()
            try:
                _run_daemon_turn(daemon, wav, seq_id=1, win=win_a)
                _run_daemon_turn(daemon, wav, seq_id=2, win=win_a)
                # Verify secret turn was NOT stored in RecentUtteranceBuffer
                scope_a = f"app:{normalize_app_bucket_id(process=win_a.process, bundle_id=win_a.bundle_id)}|hwnd:{win_a.hwnd}|title:{win_a.title}"
                rec_a = daemon._recent_utterances.query(mode="general", scope_key=scope_a)
                self.assertEqual(len(rec_a), 1)
                self.assertNotIn("sk-proj-", rec_a[0].draft)

                # Turn 3 in app B: no cross-app leakage of <recent_dictation> & ungrounded alias rejected
                _run_daemon_turn(daemon, wav, seq_id=3, win=win_b)
                self.assertNotIn("<recent_dictation", seen_user_blocks[2])
                self.assertNotIn("训练脚本", seen_user_blocks[2])
                self.assertFalse((app_dir / "hotwords" / "personal.txt").exists())

                # Turn 4 in app A: receives <recent_dictation read_only="true"> & grounds alias "派托吃"
                _run_daemon_turn(daemon, wav, seq_id=4, win=win_a)
                self.assertIn('<recent_dictation read_only="true">', seen_user_blocks[3])
                self.assertIn("派托吃", seen_user_blocks[3])
                self.assertNotIn("sk-proj-", seen_user_blocks[3])
                table = load_hotwords_table(None, env=env)
                entries_by_term = {e.term: e.aliases for e in table.entries}
                self.assertIn("PyTorch", entries_by_term)
                self.assertIn("派托吃", entries_by_term["PyTorch"])
            finally:
                daemon.stop()
                ref.close()

    def test_mixed_body_cleaned_to_empty_reclassifies_as_pure_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            # 1. Pure <vocabulary_hints> echo alongside <avi_hotword_ops> MUST be caught
            #    before _clean_model_out strips <vocabulary_hints>: falls back to asr_draft
            #    (never writes personal.txt, never swallows user speech).
            # 2. Benign empty <asr_draft_to_clean></asr_draft_to_clean> wrapper alongside
            #    valid ops MUST still reclassify to pure_command and preserve ops!
            outputs = [
                '<vocabulary_hints read_only="true">\nNoise\n</vocabulary_hints>\n'
                + _ops_tag({"op": "add_term", "term": "Zerokit"}),
                "<asr_draft_to_clean>\n</asr_draft_to_clean>\n"
                + _ops_tag({"op": "add_term", "term": "Zerokit"}),
            ]
            calls = {"n": 0}

            def _responder(body: dict[str, Any]) -> str:
                _ = body
                out = outputs[calls["n"]]
                calls["n"] += 1
                return out

            ref = self._make_responses_refiner(cfg, env, _responder)
            try:
                res_vocab = ref.refine(
                    "把 Zerokit 加到热词库",
                    mode="agent",
                    vocabulary_hints='<vocabulary_hints read_only="true">\nNoise\n</vocabulary_hints>',
                )
                res_shell = ref.refine(
                    "把 Zerokit 加到热词库",
                    mode="agent",
                    vocabulary_hints='<vocabulary_hints read_only="true">\nNoise\n</vocabulary_hints>',
                )
            finally:
                ref.close()
            self.assertEqual(calls["n"], 2)
            self.assertEqual(res_vocab.text, "把 Zerokit 加到热词库")
            self.assertEqual(res_vocab.used_fallback, "asr_draft")
            self.assertIn("protocol block", res_vocab.warning)
            self.assertIsNone(res_vocab.inline_hotwords)

            self.assertEqual(res_shell.text, "")
            self.assertFalse(res_shell.draft_backfilled)
            self.assertEqual(res_shell.used_fallback, "")
            assert res_shell.inline_hotwords is not None
            self.assertEqual(res_shell.inline_hotwords.kind, "pure_command")
            self.assertEqual(res_shell.inline_hotwords.ops, (InlineHotwordOp(op="add_term", term="Zerokit"),))
            self.assertIsNone(res_shell.inline_hotwords.parse_error)

            # Daemon end-to-end: <vocabulary_hints> pure echo MUST NOT write personal.txt and falls back cleanly
            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="VocabEcho")
            plat = _ScriptedPlatform(win)
            ref_d = self._make_responses_refiner(
                cfg,
                env,
                lambda _b: (
                    '<vocabulary_hints read_only="true">\nNoise\n</vocabulary_hints>\n'
                    + _ops_tag({"op": "add_term", "term": "Zerokit"})
                ),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(["把 Zerokit 加到热词库"]),
                refiner=ref_d,
                runtime_dir=rt_dir,
            )
            try:
                _run_daemon_turn(daemon, _make_voiced_wav(), seq_id=1, win=win)
                self.assertEqual(len(plat.deliver_calls), 1)
                self.assertEqual(plat.deliver_calls[0]["text"], "把 Zerokit 加到热词库")
                self.assertFalse((app_dir / "hotwords" / "personal.txt").exists())
            finally:
                daemon.stop()
                ref_d.close()

    def test_run_pipeline_once_and_cli_once_dry_run_vs_live(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            wav_path = home / "cmd.wav"
            wav_bytes = _make_voiced_wav()
            wav_path.write_bytes(wav_bytes)

            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="zh"),
            )
            ref = self._make_responses_refiner(
                cfg,
                env,
                lambda _b: _ops_tag({"op": "add_term", "term": "DryRunTerm"}),
            )
            try:
                # 1. run_pipeline_once(dry_run=True): preview toast, personal.txt NOT written
                plat = _ScriptedPlatform()
                res_dry = run_pipeline_once(
                    wav_bytes,
                    cfg=cfg,
                    tracker=SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=home / "no_proc"),
                    platform=plat,
                    asr_provider=_SeqAsr(["把 DryRunTerm 加到热词库"]),
                    refiner=ref,
                    dry_run=True,
                    env=env,
                    mode="general",
                )
                self.assertTrue(res_dry.ok)
                self.assertEqual(res_dry.final_text, "")
                self.assertEqual(len(plat.deliver_calls), 0)
                self.assertIsNotNone(res_dry.inline_hotwords_apply)
                assert res_dry.inline_hotwords_apply is not None
                self.assertIn("[预览]", res_dry.inline_hotwords_apply.toast_text)
                self.assertFalse((app_dir / "hotwords" / "personal.txt").exists())

                # 2. cli_run._run_wav_or_live with dry_run=True: prints [hotwords] to stderr, nothing to stdout
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with (
                    patch("agent_voice_input.daemon_pipeline.run_pipeline_once", return_value=res_dry),
                    patch("agent_voice_input.daemon.create_platform", return_value=plat),
                    contextlib.redirect_stdout(out_buf),
                    contextlib.redirect_stderr(err_buf),
                ):
                    rc = cli_run._run_wav_or_live(
                        wav_file=wav_path,
                        audio_source="file",
                        duration=2.0,
                        dry_run=True,
                        title=None,
                        cfg=cfg,
                        env=env,
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(out_buf.getvalue(), "")
                self.assertIn("[hotwords] [预览]", err_buf.getvalue())

                # 3. run_pipeline_once(dry_run=False): writes personal.txt, never pastes
                res_live = run_pipeline_once(
                    wav_bytes,
                    cfg=cfg,
                    tracker=SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=home / "no_proc"),
                    platform=plat,
                    asr_provider=_SeqAsr(["把 DryRunTerm 加到热词库"]),
                    refiner=ref,
                    dry_run=False,
                    env=env,
                    mode="general",
                )
                self.assertTrue(res_live.ok)
                self.assertEqual(res_live.final_text, "")
                self.assertEqual(len(plat.deliver_calls), 0)
                self.assertIn("DryRunTerm", (app_dir / "hotwords" / "personal.txt").read_text(encoding="utf-8"))
            finally:
                ref.close()

    def test_refiner_core_empty_shell_unclosed_and_all_rejected_safely_backfill_draft(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _env_for_home(Path(td))
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            outputs = [
                # 1. Empty <asr_draft_to_clean> wrapper + all-invalid ops -> anti-swallow backfills draft!
                '<asr_draft_to_clean></asr_draft_to_clean>\n<avi_hotword_ops>{"v":1,"ops":[{"op":"bad","term":"X"}]}</avi_hotword_ops>',
                # 2. Unclosed truncated JSON -> anti-swallow backfills draft, ZERO JSON leak!
                '<avi_hotword_ops>{"v":1,"ops":[{"op":"add_term","term":"Trunc',
                # 3. Ungrounded remove_term with empty body -> anti-swallow backfills draft!
                '<avi_hotword_ops>{"v":1,"ops":[{"op":"remove_term","term":"NotSpoken"}]}</avi_hotword_ops>',
            ]
            idx = {"n": 0}

            def _responder(_body: dict[str, Any]) -> str:
                out = outputs[idx["n"]]
                idx["n"] += 1
                return out

            ref = self._make_responses_refiner(cfg, env, _responder)
            draft = "把 KestrelDB 加进热词库"
            try:
                for i in range(3):
                    res = ref.refine(draft, mode="agent")
                    self.assertEqual(res.text, draft, f"case {i} failed anti-swallow: {res.text!r}")
                    self.assertTrue(res.draft_backfilled, f"case {i} expected draft backfill")
                    self.assertEqual(res.used_fallback, "", f"case {i} fell back")
                    assert res.inline_hotwords is not None
                    self.assertEqual(res.inline_hotwords.kind, "normal")
                    self.assertEqual(res.inline_hotwords.ops, ())
            finally:
                ref.close()
            self.assertEqual(idx["n"], 3)  # Zero retries across all cases

    def test_mixed_body_with_protocol_echo_falls_back_without_swallowing_body(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _env_for_home(Path(td))
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            draft = "请明天发合同，顺便把 KestrelDB 加进热词库"
            echoed_out = (
                '请明天发合同。\n'
                '<recent_dictation read_only="true">\n#1 draft: 查一下私信\n</recent_dictation>\n'
                + _ops_tag({"op": "add_term", "term": "KestrelDB"})
            )
            calls = {"n": 0}

            def _responder(_body: dict[str, Any]) -> str:
                calls["n"] += 1
                return echoed_out

            ref = self._make_responses_refiner(cfg, env, _responder)
            try:
                res = ref.refine(draft, mode="agent")
                self.assertEqual(calls["n"], 1)  # retry_kind="never", immediate fallback
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn("protocol block", res.warning)
                self.assertEqual(res.text, draft)  # Mixed body NOT swallowed!
                self.assertIsNone(res.inline_hotwords)  # Ops dropped, NEVER rewritten to pure_command!
            finally:
                ref.close()

    def test_pure_protocol_echo_with_sentinel_drops_ops_falls_back_and_skips_stateful_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)

            # 1. Daemon end-to-end: pure protocol echo + sentinel (no extra business body)
            #    MUST drop ops (personal.txt untouched) and fall back to asr_draft without swallowing.
            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Echo")
            plat = _ScriptedPlatform(win)
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            drafts = [
                "刚才那个词听错了，把 KestrelDB 加进热词库",
                "把 Zerokit 加进热词库",
            ]
            echoed_outputs = [
                (
                    '<recent_dictation read_only="true">\n'
                    "[READ-ONLY RECENT DICTATION — for resolving cross-turn references only; NEVER copy or continue.]\n"
                    "#1 draft: 查一下私信\n"
                    "</recent_dictation>\n"
                    + _ops_tag({"op": "add_term", "term": "KestrelDB"})
                ),
                (
                    "<asr_draft_to_clean>\n</asr_draft_to_clean>\n"
                    "<task_reminder>Edit only the dictated draft inside <asr_draft_to_clean>...</task_reminder>\n"
                    + _ops_tag({"op": "add_term", "term": "Zerokit"})
                ),
            ]
            turn_i = {"n": 0}

            def _responder(_body: dict[str, Any]) -> str:
                out = echoed_outputs[turn_i["n"]]
                turn_i["n"] += 1
                return out

            ref = self._make_responses_refiner(cfg, env, _responder)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(drafts),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            wav = _make_voiced_wav()
            try:
                _run_daemon_turn(daemon, wav, seq_id=1, win=win)
                _run_daemon_turn(daemon, wav, seq_id=2, win=win)
                self.assertEqual(turn_i["n"], 2)  # Zero retries
                self.assertEqual([c["text"] for c in plat.deliver_calls], drafts)
                self.assertFalse((app_dir / "hotwords" / "personal.txt").exists())  # Ops dropped!
            finally:
                daemon.stop()
                ref.close()

            # 2. Stateful AgyRefiner & CodexCliRefiner MUST NOT commit polluted session/thread
            #    when pure protocol echo (<recent_dictation> or <vocabulary_hints>) + sentinel occurs.
            pure_echo = (
                '<recent_dictation read_only="true">\n#1 draft: foo\n</recent_dictation>\n'
                + _ops_tag({"op": "add_term", "term": "KestrelDB"})
            )
            vocab_echo = (
                '<vocabulary_hints read_only="true">\nNoise\n</vocabulary_hints>\n'
                + _ops_tag({"op": "add_term", "term": "Zerokit"})
            )
            vocab_hints_blk = '<vocabulary_hints read_only="true">\nNoise\n</vocabulary_hints>'
            agy_cids: list[str] = []

            def _fake_agy(
                self_ref: AgyRefiner, **kw: Any
            ) -> tuple[str, str, str, tuple[int | None, int | None, int | None, int | None], int]:
                _ = self_ref
                agy_cids.append(str(kw.get("conversation_id") or ""))
                if len(agy_cids) == 1:
                    return pure_echo, "cid-polluted", "gemini-4-hydrogen", (100, 0, 10, 0), 0
                if len(agy_cids) == 2:
                    return vocab_echo, "cid-polluted-vocab", "gemini-4-hydrogen", (100, 0, 10, 0), 0
                return "正常输出", "cid-clean", "gemini-4-hydrogen", (100, 0, 10, 0), 0

            cfg_agy = Config(
                refiner=RefinerConfig(provider="agy", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            ref_agy = AgyRefiner(cfg_agy, env=env, runtime_dir=rt_dir)
            try:
                with (
                    patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=("fake-agy", "")),
                    patch.object(AgyRefiner, "_run_acp_session", new=_fake_agy),
                ):
                    r_echo = ref_agy.refine("把 KestrelDB 加进热词库", session_key="agy-echo", mode="agent")
                    r_vocab = ref_agy.refine(
                        "把 Zerokit 加进热词库",
                        session_key="agy-echo",
                        mode="agent",
                        vocabulary_hints=vocab_hints_blk,
                    )
                    r_next = ref_agy.refine("普通一句话", session_key="agy-echo", mode="agent")
            finally:
                ref_agy.close()
            for r_chk in (r_echo, r_vocab):
                self.assertEqual(r_chk.used_fallback, "asr_draft")
                self.assertIsNone(r_chk.inline_hotwords)
            self.assertEqual(agy_cids, ["", "", ""])  # Next turns cold-started, never resumed polluted cid!
            self.assertEqual(r_next.text, "正常输出")

            codex_resumes: list[str] = []
            unsubscribed: list[tuple[int, str]] = []

            def _fake_codex(
                self_ref: CodexCliRefiner, **kw: Any
            ) -> tuple[str, str, int, str, str, tuple[int | None, int | None, int | None, int | None], int | None, int, str]:
                _ = self_ref
                builder = kw.get("turn_text_builder")
                built = builder(1, "gpt-6.1-terra", "low") if callable(builder) else ("", "", "", True)
                resume_tid = str(built[0]) if built else ""
                codex_resumes.append(resume_tid)
                if len(codex_resumes) == 1:
                    return (pure_echo, "thr-polluted", 1, "gpt-6.1-terra", "low", (100, 0, 10, 0), 100, 1, "plus")
                if len(codex_resumes) == 2:
                    return (vocab_echo, "thr-polluted-vocab", 1, "gpt-6.1-terra", "low", (100, 0, 10, 0), 100, 1, "plus")
                return ("正常输出", "thr-clean", 1, "gpt-6.1-terra", "low", (100, 0, 10, 0), 100, 1, "plus")

            cfg_codex = Config(
                refiner=RefinerConfig(provider="codex-cli", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            ref_codex = CodexCliRefiner(cfg_codex, env=env, runtime_dir=rt_dir)
            try:
                with (
                    patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=("fake-codex", "")),
                    patch.object(CodexCliRefiner, "_run_app_server_session", new=_fake_codex),
                    patch.object(
                        CodexCliRefiner,
                        "_unsubscribe_thread_on_live_worker",
                        side_effect=lambda ep, tid: unsubscribed.append((ep, tid)),
                    ),
                ):
                    c_echo = ref_codex.refine("把 KestrelDB 加进热词库", session_key="codex-echo", mode="agent")
                    c_vocab = ref_codex.refine(
                        "把 Zerokit 加进热词库",
                        session_key="codex-echo",
                        mode="agent",
                        vocabulary_hints=vocab_hints_blk,
                    )
                    c_next = ref_codex.refine("普通一句话", session_key="codex-echo", mode="agent")
            finally:
                ref_codex.close()
            for c_chk in (c_echo, c_vocab):
                self.assertEqual(c_chk.used_fallback, "asr_draft")
                self.assertIsNone(c_chk.inline_hotwords)
            self.assertEqual(unsubscribed, [(1, "thr-polluted"), (1, "thr-polluted-vocab")])
            self.assertEqual(codex_resumes, ["", "", ""])  # Next turns cold-started, never resumed polluted thread!
            self.assertEqual(c_next.text, "正常输出")

    def test_inline_commands_disabled_zero_touch_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _env_for_home(Path(td))
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=False),
            )
            raw_literal = '文档示例 <avi_hotword_ops>{"v":1,"ops":[{"op":"add_term","term":"KeepRaw"'
            ref = self._make_responses_refiner(cfg, env, lambda _b: raw_literal)
            try:
                with patch(
                    "agent_voice_input.refiner_core.strip_and_parse_inline_hotwords",
                    side_effect=AssertionError("must not call strip_and_parse_inline_hotwords when disabled"),
                ):
                    res = ref.refine(raw_literal, mode="agent")
                self.assertEqual(res.text, raw_literal)
                self.assertEqual(res.used_fallback, "")
                self.assertIsNone(res.inline_hotwords)
            finally:
                ref.close()

    def test_recent_buffer_scope_hygiene_and_injected_only_grounding(self) -> None:
        # 1. Scope key isolation: agent session > workspace (never merged by terminal app), general app+title+gen, drift disabled
        snap = SessionSnapshot(
            match=SessionMatch(cli="codex", session_id="sess-1", jsonl_path="/tmp/x.jsonl", cwd="/ws/a", matched_by="cwd"),
            generation=1,
            clean_turns=(),
            git_status="",
            byte_offset=0,
            hotwords=(),
        )
        term_a = ForegroundWindow(hwnd=10, process="Terminal", bundle_id="com.apple.Terminal", title="tab-a")
        term_b = ForegroundWindow(hwnd=11, process="Terminal", bundle_id="com.apple.Terminal", title="tab-b")
        st_sess = _Stage1State(t_total0=0.0, win=term_a, eff_mode="agent", snap=snap, workspace_cwd="/ws/a")
        st_ws_a = _Stage1State(t_total0=0.0, win=term_a, eff_mode="agent", workspace_cwd="/ws/a")
        st_ws_b = _Stage1State(t_total0=0.0, win=term_b, eff_mode="agent", workspace_cwd="/ws/b")
        st_ambig = _Stage1State(t_total0=0.0, win=term_a, eff_mode="agent")
        st_drift = _Stage1State(
            t_total0=0.0,
            win=ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Alice", origin_drifted=True),
            eff_mode="general",
        )
        st_gen_a = _Stage1State(
            t_total0=0.0,
            win=ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Alice"),
            eff_mode="general",
        )
        st_gen_b = _Stage1State(
            t_total0=0.0,
            win=ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Bob"),
            eff_mode="general",
        )
        st_gen_same_title_1 = _Stage1State(
            t_total0=0.0,
            win=ForegroundWindow(hwnd=1, process="Notes", bundle_id="com.apple.Notes", title="Untitled"),
            eff_mode="general",
        )
        st_gen_same_title_2 = _Stage1State(
            t_total0=0.0,
            win=ForegroundWindow(hwnd=2, process="Notes", bundle_id="com.apple.Notes", title="Untitled"),
            eff_mode="general",
        )
        st_gen_no_win_id = _Stage1State(
            t_total0=0.0,
            win=ForegroundWindow(hwnd=0, process="Notes", bundle_id="com.apple.Notes", title=""),
            eff_mode="general",
        )
        self.assertTrue(_resolve_recent_utterance_scope_key(st_sess).startswith("session:"))
        self.assertEqual(_resolve_recent_utterance_scope_key(st_ws_a), "ws:/ws/a")
        self.assertEqual(_resolve_recent_utterance_scope_key(st_ws_b), "ws:/ws/b")
        self.assertNotEqual(_resolve_recent_utterance_scope_key(st_ws_a), _resolve_recent_utterance_scope_key(st_ws_b))
        self.assertEqual(_resolve_recent_utterance_scope_key(st_ambig), "")
        self.assertEqual(_resolve_recent_utterance_scope_key(st_drift), "")
        self.assertNotEqual(
            _resolve_recent_utterance_scope_key(st_gen_a),
            _resolve_recent_utterance_scope_key(st_gen_b),
        )
        self.assertNotEqual(
            _resolve_recent_utterance_scope_key(st_gen_same_title_1),
            _resolve_recent_utterance_scope_key(st_gen_same_title_2),
        )
        self.assertIn("hwnd:1", _resolve_recent_utterance_scope_key(st_gen_same_title_1))
        self.assertIn("title:Untitled", _resolve_recent_utterance_scope_key(st_gen_same_title_1))
        self.assertEqual(_resolve_recent_utterance_scope_key(st_gen_no_win_id), "")
        self.assertNotEqual(
            _resolve_recent_utterance_scope_key(st_gen_a, history_gen=0),
            _resolve_recent_utterance_scope_key(st_gen_a, history_gen=1),
        )
        # Medium 8: Long window titles (>80 chars) sharing identical 80-char prefix MUST NOT collide
        long_prefix = "A" * 80
        st_long_1 = _Stage1State(
            t_total0=0.0,
            win=ForegroundWindow(hwnd=42, process="Chrome", bundle_id="com.google.Chrome", title=f"{long_prefix} - Page One"),
            eff_mode="general",
        )
        st_long_2 = _Stage1State(
            t_total0=0.0,
            win=ForegroundWindow(hwnd=42, process="Chrome", bundle_id="com.google.Chrome", title=f"{long_prefix} - Page Two"),
            eff_mode="general",
        )
        key_long_1 = _resolve_recent_utterance_scope_key(st_long_1)
        key_long_2 = _resolve_recent_utterance_scope_key(st_long_2)
        self.assertNotEqual(key_long_1, key_long_2)
        self.assertIn(f"title:{long_prefix}#", key_long_1)
        self.assertIn(f"title:{long_prefix}#", key_long_2)
        buf_long = RecentUtteranceBuffer()
        buf_long.record("第一页内容", "第一页内容", mode="general", scope_key=key_long_1, now=1.0)
        self.assertEqual(buf_long.query(mode="general", scope_key=key_long_2, now=2.0), ())
        self.assertEqual(len(buf_long.query(mode="general", scope_key=key_long_1, now=2.0)), 1)

        # 2. Model display & grounding share the exact same truncated <recent_dictation>:
        #    a middle-omitted token in an overlong recent entry MUST NOT secretly ground!
        with tempfile.TemporaryDirectory() as td:
            env = _env_for_home(Path(td))
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            overlong = "前" * 85 + " 派托吃 " + "后" * 95
            recent = (
                RecentUtterance(draft=overlong, final=overlong, timestamp=1.0, mode="general", scope_key="s"),
            )
            seen_blocks: list[str] = []

            def _responder(body: dict[str, Any]) -> str:
                seen_blocks.append(body["input"][-1]["content"][0]["text"])
                return _ops_tag({"op": "add_alias", "term": "PyTorch", "alias": "派托吃"})

            ref = self._make_responses_refiner(cfg, env, _responder)
            try:
                res_trunc = ref.refine("add PyTorch alias to hotwords", mode="general", recent_utterances=recent)
                self.assertIn('<recent_dictation read_only="true">', seen_blocks[0])
                self.assertNotIn("派托吃", seen_blocks[0])
                # Rejected AND backfilled (anti-swallow)
                self.assertEqual(res_trunc.text, "add PyTorch alias to hotwords")
                self.assertTrue(res_trunc.draft_backfilled)
                assert res_trunc.inline_hotwords is not None
                self.assertEqual(res_trunc.inline_hotwords.kind, "normal")
                self.assertEqual(res_trunc.inline_hotwords.ops, ())
                self.assertTrue(any("ungrounded alias" in r for r in res_trunc.inline_hotwords.rejected_reasons))
            finally:
                ref.close()

        # 3. inline_commands=False, no_paste=True, and general clipboard-only/failed delivery
        #    MUST NOT write to RecentUtteranceBuffer
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            rt_dir.mkdir(parents=True, exist_ok=True)
            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Alice")
            wav = _make_voiced_wav()

            class _ClipboardOnlyPlatform(_ScriptedPlatform):
                def deliver_text(self, text: str, **kw: Any) -> PasteOutcome:
                    self.deliver_calls.append({"text": text, **kw})
                    return PasteOutcome(False, True, "window_changed", self.win.process, False)

            for inline_on, no_paste, clip_only in (
                (False, False, False),
                (True, True, False),
                (True, False, True),
            ):
                cfg_h = Config(
                    refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                    hotwords=HotwordsConfig(inline_commands=inline_on),
                )
                ref_h = self._make_responses_refiner(cfg_h, env, lambda _b: "普通输出。")
                plat_h = _ClipboardOnlyPlatform(win) if clip_only else _ScriptedPlatform(win)
                daemon_h = VoiceInputDaemon(
                    cfg_h,
                    env=env,
                    platform=plat_h,
                    asr_provider=_SeqAsr(["今天天气不错"]),
                    refiner=ref_h,
                    runtime_dir=rt_dir,
                )
                try:
                    _run_daemon_turn(daemon_h, wav, seq_id=1, win=win, no_paste=no_paste)
                    scope_w = f"app:{normalize_app_bucket_id(process=win.process, bundle_id=win.bundle_id)}|hwnd:{win.hwnd}|title:{win.title}"
                    self.assertEqual(
                        daemon_h._recent_utterances.query(mode="general", scope_key=scope_w),
                        (),
                        f"unexpected recent buffer write for inline_on={inline_on}, no_paste={no_paste}, clip_only={clip_only}",
                    )
                finally:
                    daemon_h.stop()
                    ref_h.close()

    def test_daemon_secret_in_command_blocked_and_generic_toast_zero_echo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            syn_sk = "sk-" + "proj-" + "Q" * 32
            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Sec")
            plat = _ScriptedPlatform(win)
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="zh"),
            )
            drafts = [
                f"把 {syn_sk} 加进热词库",
                f"顺便发下这个，另外把 {syn_sk} 加到热词库",
            ]
            turn = {"i": 0}

            def _responder(_b: dict[str, Any]) -> str:
                i = turn["i"]
                turn["i"] += 1
                if i == 0:
                    return _ops_tag({"op": "add_term", "term": syn_sk})
                return "顺便发下这个。\n" + _ops_tag({"op": "add_term", "term": syn_sk})

            ref = self._make_responses_refiner(cfg, env, _responder)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(drafts),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            wav = _make_voiced_wav()
            try:
                _run_daemon_turn(daemon, wav, seq_id=1, win=win)
                _run_daemon_turn(daemon, wav, seq_id=2, win=win)
                self.assertFalse((app_dir / "hotwords" / "personal.txt").exists())
                toasts = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 2)
                for t in toasts:
                    self.assertEqual(t.get("duration_ms"), 6000)
                    self.assertEqual(t["text"], SECRET_REJECTED_TOAST)
                    self.assertNotIn(syn_sk, t["text"])
            finally:
                daemon.stop()
                ref.close()

    def test_partial_asr_missed_chunks_forbids_pure_command_fast_exit_and_stashes_audio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)

            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
            plat = _ScriptedPlatform(win)
            st = _Stage1State(
                t_total0=0.0,
                win=win,
                eff_mode="general",
                asr_res=AsrResult(text="把 KestrelDB 加进热词库", provider="fake", model="m", latency_ms=5),
                asr_missed_chunks=1,
            )
            ref_res = RefinerResult(
                text="",
                provider="openai",
                model="gpt-test",
                latency_ms=10,
                inline_hotwords=InlineHotwordParseResult(
                    kind="pure_command",
                    clean_body="",
                    ops=(InlineHotwordOp("add_term", "KestrelDB"),),
                    had_sentinel=True,
                ),
            )
            task = _QueuedUtterance(
                seq_id=1,
                raw_wav=_make_voiced_wav(),
                audio_source="fake",
                origin_win=win,
                cancel_token=CancelToken(),
            )
            stashed = {"called": 0}
            delivered: list[str] = []

            def _stash() -> str:
                stashed["called"] += 1
                return str(rt_dir / "failed" / "rec_1.wav")

            outcome = finalize_commit_slot_outcome(
                task=task,
                st=st,
                slot_exc=None,
                stage2_ref_res=ref_res,
                stop_evt=threading.Event(),
                platform=plat,
                tracker=None,
                env=env,
                asr_provider=None,
                refiner=None,
                redact_fn=lambda e: str(e),
                summarize_fn=lambda res: build_pipeline_summary(1, res),
                stash_fn=_stash,
                deliver_fn=lambda _t, txt, _w, _v: (
                    delivered.append(txt) or PasteOutcome(True, True, "ok", "WeChat", True)
                ),
                inline_commands_enabled=True,
            )
            assert outcome is not None
            summary, hud_st, _, _ = outcome
            self.assertEqual(delivered, [])  # Pure command MUST NEVER paste raw command text!
            self.assertFalse(summary["ok"])
            self.assertEqual(summary["skipped_reason"], "partial_asr")
            self.assertEqual(summary["delivery_status"], "undelivered_recoverable")
            self.assertEqual(stashed["called"], 1)
            self.assertEqual(summary["saved_audio"], str(rt_dir / "failed" / "rec_1.wav"))
            self.assertEqual(hud_st, "partial_asr")
            self.assertIsNone(st.inline_hotwords_apply)
            self.assertFalse((app_dir / "hotwords" / "personal.txt").exists())

            # Mixed utterance with asr_missed_chunks > 0: delivers clean body, stashes failed/,
            # emits partial_asr, and MUST NOT write personal.txt!
            st_mix = _Stage1State(
                t_total0=0.0,
                win=win,
                eff_mode="general",
                asr_res=AsrResult(text="帮我看下配置，把 KestrelDB 加进词库", provider="fake", model="m", latency_ms=5),
                asr_missed_chunks=1,
            )
            ref_mix = RefinerResult(
                text="帮我看下配置。",
                provider="openai",
                model="gpt-test",
                latency_ms=10,
                inline_hotwords=InlineHotwordParseResult(
                    kind="mixed",
                    clean_body="帮我看下配置。",
                    ops=(InlineHotwordOp("add_term", "KestrelDB"),),
                    had_sentinel=True,
                ),
            )
            task_mix = _QueuedUtterance(
                seq_id=2,
                raw_wav=_make_voiced_wav(),
                audio_source="fake",
                origin_win=win,
                cancel_token=CancelToken(),
            )
            mix_delivered: list[str] = []
            mix_outcome = finalize_commit_slot_outcome(
                task=task_mix,
                st=st_mix,
                slot_exc=None,
                stage2_ref_res=ref_mix,
                stop_evt=threading.Event(),
                platform=plat,
                tracker=None,
                env=env,
                asr_provider=None,
                refiner=None,
                redact_fn=lambda e: str(e),
                summarize_fn=lambda res: build_pipeline_summary(2, res),
                stash_fn=_stash,
                deliver_fn=lambda _t, txt, _w, _v: (
                    mix_delivered.append(txt) or PasteOutcome(True, True, "ok", "WeChat", True)
                ),
                inline_commands_enabled=True,
            )
            assert mix_outcome is not None
            mix_summary, mix_hud_st, _, _ = mix_outcome
            self.assertEqual(mix_delivered, ["帮我看下配置。"])
            self.assertEqual(stashed["called"], 2)
            self.assertEqual(mix_hud_st, "partial_asr")
            self.assertIsNone(st_mix.inline_hotwords_apply)
            self.assertFalse((app_dir / "hotwords" / "personal.txt").exists())

            # run_pipeline_once (CLI once/retry path) with asr_missed_chunks > 0:
            # pure_command NEVER pastes, NEVER writes personal.txt, stashes failed/, returns ok=False
            cfg_once = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            wav_once = _make_voiced_wav()

            class _PartialAsr:
                provider_name = "fake_asr"
                model = "fake-asr-1"

                def transcribe(self, _wav: bytes, **_kw: Any) -> AsrResult:
                    return AsrResult(
                        text="把 PartialOnceTerm 加进热词库",
                        provider="fake_asr",
                        model="fake-asr-1",
                        latency_ms=5,
                        missed_chunks=1,
                    )

            ref_once = self._make_responses_refiner(
                cfg_once,
                env,
                lambda _b: _ops_tag({"op": "add_term", "term": "PartialOnceTerm"}),
            )
            once_delivered: list[str] = []
            try:
                res_once = run_pipeline_once(
                    wav_once,
                    cfg=cfg_once,
                    asr_provider=_PartialAsr(),
                    refiner=ref_once,
                    platform=plat,
                    deliver_fn=lambda txt, _w: (
                        once_delivered.append(txt) or PasteOutcome(True, True, "ok", "WeChat", True)
                    ),
                    dry_run=False,
                    env=env,
                    mode="general",
                    audio_source="live",
                    runtime_dir=rt_dir,
                )
            finally:
                ref_once.close()
            self.assertFalse(res_once.ok)
            self.assertEqual(res_once.skipped_reason, "partial_asr")
            self.assertEqual(res_once.final_text, "")
            self.assertEqual(once_delivered, [])
            self.assertTrue(bool(res_once.saved_audio))
            self.assertIsNone(res_once.inline_hotwords_apply)
            self.assertFalse((app_dir / "hotwords" / "personal.txt").exists())

            # cli_run._run_wav_or_live surfaces partial_asr WARN + skipped on stderr, prints nothing to stdout
            wav_file_p = home / "partial_cmd.wav"
            wav_file_p.write_bytes(wav_once)
            cli_out = io.StringIO()
            cli_err = io.StringIO()
            with (
                patch("agent_voice_input.daemon_pipeline.run_pipeline_once", return_value=res_once),
                patch("agent_voice_input.daemon.create_platform", return_value=plat),
                contextlib.redirect_stdout(cli_out),
                contextlib.redirect_stderr(cli_err),
            ):
                rc_partial = cli_run._run_wav_or_live(
                    wav_file=wav_file_p,
                    audio_source="file",
                    duration=2.0,
                    dry_run=False,
                    title=None,
                    cfg=cfg_once,
                    env={**env, "DISPLAY": ":0"},
                )
            self.assertEqual(rc_partial, 1)
            self.assertEqual(cli_out.getvalue(), "")
            self.assertIn("voiced audio chunk(s) returned empty ASR", cli_err.getvalue())
            self.assertIn("skipped: partial_asr", cli_err.getvalue())

    def test_recent_buffer_reset_on_oauth_account_switch_with_general_history_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            auth_dir = app_dir / "auth"
            auth_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            auth_file = auth_dir / "chatgpt.json"
            auth_file.write_text('{"account":"A"}\n', encoding="utf-8")

            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
            plat = _ScriptedPlatform(win)
            cfg = Config(
                refiner=RefinerConfig(
                    provider="chatgpt",
                    general_history=GeneralHistoryConfig(enabled=False),
                ),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            self.assertFalse(cfg.refiner.general_history.enabled)

            snap_a = ("default", "acct-sub-A", "connected", True, True, False)
            snap_b = ("default", "acct-sub-B", "connected", True, True, False)
            st_a = {
                "status": "connected",
                "profile": "default",
                "account_id": "acct-sub-A",
                "has_required_scope": True,
                "permissions_ok": True,
                "corrupted": False,
            }
            st_b = {**st_a, "account_id": "acct-sub-B"}
            state: dict[str, Any] = {"st": st_a, "snap": snap_a, "sig": (1, 1, 1, 1)}

            def _fake_stat_sig(_auth_dir: Path) -> tuple[int, ...]:
                return state["sig"]

            def _fake_inspect(_self: Any) -> tuple[dict[str, Any], tuple[Any, ...]]:
                return dict(state["st"]), state["snap"]

            class _FakeChatGptRefiner:
                provider_name = "chatgpt"
                model = "gpt-5.4-mini"

                def close(self) -> None:
                    pass

            with (
                patch("agent_voice_input.daemon.oauth_stat_signature", side_effect=_fake_stat_sig),
                patch.object(VoiceInputDaemon, "_inspect_oauth_state", _fake_inspect),
                patch(
                    "agent_voice_input.daemon.create_refiner",
                    side_effect=lambda *a, **kw: _FakeChatGptRefiner(),
                ),
            ):
                daemon = VoiceInputDaemon(
                    cfg,
                    env=env,
                    platform=plat,
                    asr_provider=_SeqAsr([]),
                    runtime_dir=rt_dir,
                )
                try:
                    scope = f"app:{normalize_app_bucket_id(process=win.process, bundle_id=win.bundle_id)}|hwnd:{win.hwnd}|title:{win.title}"
                    daemon._recent_utterances.record(
                        "账号A的口述",
                        "账号A的口述。",
                        mode="general",
                        scope_key=scope,
                    )
                    old_buf = daemon._recent_utterances
                    old_gen = daemon._general_history_gen
                    self.assertEqual(len(old_buf.query(mode="general", scope_key=scope)), 1)

                    # Switch OAuth account from A -> B with general_history.enabled=False
                    state["st"] = st_b
                    state["snap"] = snap_b
                    state["sig"] = (2, 2, 2, 2)
                    swapped = daemon._maybe_hot_reload_oauth_refiner()
                    self.assertTrue(swapped)
                    self.assertIsNot(daemon._recent_utterances, old_buf)
                    self.assertGreater(daemon._general_history_gen, old_gen)
                    self.assertEqual(daemon._recent_utterances.query(mode="general", scope_key=scope), ())
                    self.assertFalse(daemon._is_active_recent_utterances(old_buf, expected_gen=old_gen))
                finally:
                    daemon.stop()

    def test_mixed_delivery_failure_and_partial_asr_suppress_hotword_toast_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")

            class _FailDeliverPlatform(_ScriptedPlatform):
                def deliver_text(self, text: str, **kw: Any) -> PasteOutcome:
                    self.deliver_calls.append({"text": text, **kw})
                    return PasteOutcome(False, False, "paste_failed", self.win.process, False)

            plat = _FailDeliverPlatform(win)
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            ref = self._make_responses_refiner(
                cfg,
                env,
                lambda _b: "帮我看下配置。\n" + _ops_tag({"op": "add_term", "term": "KeepToastTerm"}),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(["帮我看下配置，顺便把 KeepToastTerm 加进词库"]),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            wav = _make_voiced_wav()
            try:
                _run_daemon_turn(daemon, wav, seq_id=1, win=win)
                # Hotword still applied, but trailing hotword toast MUST NOT overwrite paste_failed_retry
                self.assertIn("KeepToastTerm", (app_dir / "hotwords" / "personal.txt").read_text(encoding="utf-8"))
                hud_states = [c.get("state") for c in plat.hud_calls]
                self.assertIn("paste_failed_retry", hud_states)
                hotword_toasts = [
                    c for c in plat.hud_calls if c.get("layer") == "toast" and "KeepToastTerm" in str(c.get("text") or "")
                ]
                self.assertEqual(hotword_toasts, [])
            finally:
                daemon.stop()
                ref.close()

    def test_oauth_account_pin_passed_with_recent_utterances_when_general_history_disabled(self) -> None:
        """A3 regression: with general_history disabled, both general and agent turns MUST pass
        pinned_profile & expected_account_sub to OAuth-pin-capable refiners so recent_utterances
        captured under account A can never be sent under account B after a mid-flight switch."""
        import time

        from agent_voice_input.daemon_pipeline import _Stage1State, _build_refine_kwargs
        from agent_voice_input.inline_hotwords import RecentUtterance
        from agent_voice_input.llm_common import AsrResult

        win = ForegroundWindow(hwnd=7, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
        recent = (
            RecentUtterance(
                draft="刚才说了卡夫卡",
                final="刚才说了卡夫卡。",
                timestamp=time.monotonic(),
                mode="general",
                scope_key="app:wechat|hwnd:7|title:Chat",
            ),
        )
        for mode in ("general", "agent"):
            st = _Stage1State(
                t_total0=time.monotonic(),
                queue_wait_ms=0,
                win=win,
                eff_mode=mode,
                asr_res=AsrResult(
                    text="刚才那个卡夫卡听错了，是 Kafka，加进词库",
                    provider="fake",
                    model="m",
                    latency_ms=1,
                ),
            )
            kw = _build_refine_kwargs(
                st,
                tracker=None,
                general_history_enabled=False,
                recent_utterances=recent,
                oauth_pinned_profile="work",
                oauth_expected_account_sub="sub-account-A",
                supports_oauth_account_pin=True,
            )
            self.assertEqual(kw.get("pinned_profile"), "work", mode)
            self.assertEqual(kw.get("expected_account_sub"), "sub-account-A", mode)
            self.assertEqual(kw.get("recent_utterances"), recent, mode)

        # Control: non-OAuth-pin refiner does not receive OAuth pinning kwargs
        st_plain = _Stage1State(t_total0=time.monotonic(), queue_wait_ms=0, win=win, eff_mode="general")
        kw_plain = _build_refine_kwargs(
            st_plain,
            tracker=None,
            general_history_enabled=False,
            recent_utterances=recent,
            oauth_pinned_profile="work",
            oauth_expected_account_sub="sub-account-A",
            supports_oauth_account_pin=False,
        )
        self.assertNotIn("pinned_profile", kw_plain)
        self.assertNotIn("expected_account_sub", kw_plain)

    def test_selftest_wav_with_deliver_true_never_mutates_personal_hotwords(self) -> None:
        """A4.1 regression: selftest_wav (even with deliver=True) must preview inline hotwords
        without mutating real personal.txt on disk."""
        from agent_voice_input.daemon_pipeline import run_selftest_wav_request

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            (app_dir / "hotwords").mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            personal = app_dir / "hotwords" / "personal.txt"
            personal.write_text("OriginalTerm\n", encoding="utf-8")

            wav_path = home / "sample.wav"
            wav_path.write_bytes(_make_voiced_wav())
            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
            plat = _ScriptedPlatform(win)
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            creds = resolve_credentials(cfg, env)

            # 1. Pure command with deliver=True
            ref_pure = self._make_responses_refiner(
                cfg, env, lambda _b: _ops_tag({"op": "add_term", "term": "SelftestPureTerm"})
            )
            # 2. Mixed command with deliver=True
            ref_mixed = self._make_responses_refiner(
                cfg,
                env,
                lambda _b: "测试正文。\n" + _ops_tag({"op": "add_term", "term": "SelftestMixedTerm"}),
            )
            try:
                summary_pure = run_selftest_wav_request(
                    {"no_diag": True},
                    wav_path=wav_path,
                    origin_win=win,
                    deliver=True,
                    eff_deadline=None,
                    stop_evt=threading.Event(),
                    cancel_token=None,
                    peer_disconnected=None,
                    cfg=cfg,
                    creds=creds,
                    selftest_tracker=None,
                    asr_provider=_SeqAsr(["把 SelftestPureTerm 加进热词库"]),
                    refiner=ref_pure,
                    platform=plat,
                    runtime_dir=rt_dir,
                    env=env,
                    known_cwds_snap=(),
                    alloc_seq_fn=lambda _no_diag: 1,
                    deliver_for_selftest_fn=lambda txt, **kw: plat.deliver_text(txt, **kw),
                    build_summary_fn=lambda seq, res, dry: build_pipeline_summary(seq, res, dry_run=dry),
                    record_diag_fn=lambda _s: None,
                )
                self.assertTrue(summary_pure.get("ok"), summary_pure)
                self.assertIs(summary_pure["summary"]["inline_hotwords_changed"], False, summary_pure)
                self.assertEqual(personal.read_text(encoding="utf-8"), "OriginalTerm\n")
                self.assertEqual(plat.deliver_calls, [])

                summary_mixed = run_selftest_wav_request(
                    {"no_diag": True},
                    wav_path=wav_path,
                    origin_win=win,
                    deliver=True,
                    eff_deadline=None,
                    stop_evt=threading.Event(),
                    cancel_token=None,
                    peer_disconnected=None,
                    cfg=cfg,
                    creds=creds,
                    selftest_tracker=None,
                    asr_provider=_SeqAsr(["测试正文，顺便把 SelftestMixedTerm 加进词库"]),
                    refiner=ref_mixed,
                    platform=plat,
                    runtime_dir=rt_dir,
                    env=env,
                    known_cwds_snap=(),
                    alloc_seq_fn=lambda _no_diag: 2,
                    deliver_for_selftest_fn=lambda txt, **kw: plat.deliver_text(txt, **kw),
                    build_summary_fn=lambda seq, res, dry: build_pipeline_summary(seq, res, dry_run=dry),
                    record_diag_fn=lambda _s: None,
                )
                self.assertTrue(summary_mixed.get("ok"), summary_mixed)
                self.assertIs(summary_mixed["summary"]["inline_hotwords_changed"], False, summary_mixed)
                self.assertEqual(personal.read_text(encoding="utf-8"), "OriginalTerm\n")
                self.assertEqual(len(plat.deliver_calls), 1)
                self.assertEqual(plat.deliver_calls[0]["text"], "测试正文。")
            finally:
                ref_pure.close()
                ref_mixed.close()

    def test_daemon_no_paste_does_not_read_or_inject_recent_utterances(self) -> None:
        """A4.2 regression: no_paste turns must neither read/inject nor record RecentUtteranceBuffer."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            win = ForegroundWindow(hwnd=9, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
            plat = _ScriptedPlatform(win)
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            seen_recent_args: list[tuple[Any, ...]] = []

            from agent_voice_input.refiner_core import BaseRefiner

            class _CaptureRecentRefiner(BaseRefiner):
                provider_name = "fake"
                model = "fake-m"

                def refine(self, asr_res: Any, **kw: Any) -> RefinerResult:
                    seen_recent_args.append(tuple(kw.get("recent_utterances") or ()))
                    txt = asr_res.text if hasattr(asr_res, "text") else str(asr_res)
                    return RefinerResult(text=txt, provider="fake", model="fake-m", latency_ms=1)

            ref = _CaptureRecentRefiner()
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(["先说一句卡夫卡", "刚才那个卡夫卡听错了，把 Kafka 加进词库"]),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            wav = _make_voiced_wav()
            try:
                _run_daemon_turn(daemon, wav, seq_id=1, win=win, no_paste=False)
                _run_daemon_turn(daemon, wav, seq_id=2, win=win, no_paste=True)
                self.assertEqual(len(seen_recent_args), 2)
                self.assertEqual(seen_recent_args[1], (), "no_paste turn must not read or inject recent_utterances")
            finally:
                daemon.stop()

    def test_daemon_hotword_lock_busy_does_not_block_ordered_commit_queue(self) -> None:
        """A4.3 regression: bounded hotwords edit lock timeout skips cleanly and unblocks subsequent utterances."""
        from agent_voice_input import hotwords_edit as hwe
        from agent_voice_input import inline_hotwords as ihw

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            (app_dir / "hotwords").mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            personal = app_dir / "hotwords" / "personal.txt"
            personal.write_text("BaseTerm\n", encoding="utf-8")

            win = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
            plat = _ScriptedPlatform(win)
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            ref = self._make_responses_refiner(
                cfg,
                env,
                lambda body: (
                    _ops_tag({"op": "add_term", "term": "LockedTerm"})
                    if "LockedTerm" in body["input"][-1]["content"][0]["text"]
                    else "后续正常口述。"
                ),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(["把 LockedTerm 加进热词库", "后续正常口述"]),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            wav = _make_voiced_wav()
            log_msgs: list[str] = []
            orig_apply = ihw.apply_inline_hotword_ops

            def _short_timeout_apply(*args: Any, **kwargs: Any) -> Any:
                kwargs["lock_timeout_sec"] = 0.05
                return orig_apply(*args, **kwargs)

            try:
                with (
                    hwe.hotwords_edit_lock(personal, env=env),
                    patch("agent_voice_input.daemon_pipeline.apply_inline_hotword_ops", side_effect=_short_timeout_apply),
                    patch.object(daemon, "_log_info", side_effect=log_msgs.append),
                ):
                    _run_daemon_turn(daemon, wav, seq_id=1, win=win)
                    _run_daemon_turn(daemon, wav, seq_id=2, win=win)

                self.assertEqual(personal.read_text(encoding="utf-8"), "BaseTerm\n")
                self.assertEqual([c["text"] for c in plat.deliver_calls], ["后续正常口述。"])
                self.assertTrue(any("lock busy" in m for m in log_msgs), log_msgs)
                self.assertFalse(any("LockedTerm" in m for m in log_msgs), log_msgs)
            finally:
                daemon.stop()
                ref.close()

    def test_unclosed_sandwiched_sentinel_and_bare_ops_payload_end_to_end(self) -> None:
        """P1 #1 & P1 #2 end-to-end: unclosed sandwiched sentinel backfills full draft; bare ops JSON is blocked."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            (app_dir / "hotwords").mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            personal = app_dir / "hotwords" / "personal.txt"
            personal.write_text("BaseTerm\n", encoding="utf-8")

            win = ForegroundWindow(hwnd=7, process="WeChat", bundle_id="com.tencent.xinWeChat", title="ContractChat")
            plat = _ScriptedPlatform(win)
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            bare_json = '{"v":1,"ops":[{"op":"add_term","term":"Qdrant"}]}'
            drafts = [
                # Turn 1 (P1 #2 pure bare JSON): blocked -> pastes draft, no disk write, no RecentUtteranceBuffer
                "把 Qdrant 加进热词库",
                # Turn 2 (P1 #2 prose + trailing bare JSON): blocked -> pastes draft, no disk write, no RecentUtteranceBuffer
                "明天发合同，把 Qdrant 加进热词库",
                # Turn 3 (P1 #1 unclosed sentinel sandwiched between two prose sentences): backfills full draft
                "明天发合同，记得先让法务审核。",
                # Turn 4 (P1 #2 negative guard): draft explicitly mentions JSON with "ops" -> preserved!
                f"保留这个示例 {bare_json}",
            ]
            model_outputs = [
                bare_json,
                f"明天发合同。\n{bare_json}",
                f"明天发合同。\n<avi_hotword_ops>{bare_json}\n记得先让法务审核。",
                f"保留这个示例 {bare_json}",
            ]
            out_idx = {"n": 0}

            def _respond(_body: dict[str, Any]) -> str:
                txt = model_outputs[out_idx["n"]]
                out_idx["n"] += 1
                return txt

            ref = self._make_responses_refiner(cfg, env, _respond)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(drafts),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            wav = _make_voiced_wav()
            try:
                _run_daemon_turn(daemon, wav, seq_id=1, win=win)
                self.assertEqual((daemon.last_result or {}).get("refiner_fallback"), "asr_draft")
                self.assertIsNone((daemon.last_result or {}).get("inline_hotwords_kind"))
                _run_daemon_turn(daemon, wav, seq_id=2, win=win)
                self.assertEqual((daemon.last_result or {}).get("refiner_fallback"), "asr_draft")
                self.assertIsNone((daemon.last_result or {}).get("inline_hotwords_kind"))
                # After both bare-JSON turns, RecentUtteranceBuffer MUST remain completely empty!
                self.assertEqual(daemon._recent_utterances._buckets, {})
                self.assertEqual(personal.read_text(encoding="utf-8"), "BaseTerm\n")
                self.assertEqual([c["text"] for c in plat.deliver_calls], drafts[:2])
                for call in plat.deliver_calls:
                    self.assertNotIn('"ops"', call["text"])

                # Turn 3: unclosed sentinel between two sentences -> backfills full draft (2nd sentence NOT lost!)
                _run_daemon_turn(daemon, wav, seq_id=3, win=win)
                self.assertEqual((daemon.last_result or {}).get("refiner_fallback"), "")
                self.assertEqual((daemon.last_result or {}).get("inline_hotwords_kind"), "normal")
                self.assertEqual((daemon.last_result or {}).get("inline_hotwords_ops"), 0)
                self.assertEqual(plat.deliver_calls[2]["text"], "明天发合同，记得先让法务审核。")
                self.assertIn("记得先让法务审核", plat.deliver_calls[2]["text"])
                self.assertEqual(personal.read_text(encoding="utf-8"), "BaseTerm\n")

                # Turn 4: draft explicitly contains "ops" JSON example -> preserved intact, NOT rejected!
                _run_daemon_turn(daemon, wav, seq_id=4, win=win)
                self.assertEqual((daemon.last_result or {}).get("refiner_fallback"), "")
                self.assertEqual(plat.deliver_calls[3]["text"], drafts[3])
                self.assertEqual(personal.read_text(encoding="utf-8"), "BaseTerm\n")
            finally:
                daemon.stop()
                ref.close()

            # Direct refiner retry-loop assertion for draft_backfilled=True on sandwiched unclosed sentinel
            ref_sw = self._make_responses_refiner(
                cfg,
                env,
                lambda _b: f"明天发合同。\n<avi_hotword_ops>{bare_json}\n记得先让法务审核。",
            )
            try:
                res_sw = ref_sw.refine("明天发合同，记得先让法务审核。", mode="general")
                self.assertEqual(res_sw.text, "明天发合同，记得先让法务审核。")
                self.assertTrue(res_sw.draft_backfilled)
                self.assertEqual(res_sw.used_fallback, "")
                assert res_sw.inline_hotwords is not None
                self.assertEqual(res_sw.inline_hotwords.kind, "normal")
                self.assertEqual(res_sw.inline_hotwords.ops, ())
                self.assertEqual(res_sw.inline_hotwords.parse_error, "unclosed sentinel tag")
            finally:
                ref_sw.close()

        # Stateful AgyRefiner & CodexCliRefiner MUST block thread/conversation commit on bare ops JSON!
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = _env_for_home(Path(td))
            bare_json = '{"v":1,"ops":[{"op":"add_term","term":"Qdrant"}]}'

            def _fake_acp(
                self_ref: AgyRefiner, **kw: Any
            ) -> tuple[str, str, str, tuple[int | None, int | None, int | None, int | None], int]:
                _ = self_ref
                if kw.get("sys_prompt_appended_out") is not None:
                    kw["sys_prompt_appended_out"][0] = True
                return f"明天发合同。\n{bare_json}", "cid-bare-1", "gemini-4-hydrogen", (100, 0, 10, 0), 0

            cfg_agy = Config(
                refiner=RefinerConfig(provider="agy", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            ref_agy = AgyRefiner(cfg_agy, env=env, runtime_dir=rt)
            try:
                with (
                    patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=("fake-agy", "")),
                    patch.object(AgyRefiner, "_run_acp_session", new=_fake_acp),
                ):
                    r_agy = ref_agy.refine("明天发合同，把 Qdrant 加进词库", session_key="bare-s1", mode="agent")
                    self.assertEqual(r_agy.used_fallback, "asr_draft")
                    self.assertEqual(r_agy.text, "明天发合同，把 Qdrant 加进词库")
                    self.assertIsNone(r_agy.inline_hotwords)
                    st = ref_agy._threads.get(("bare-s1", "agent"))
                    self.assertEqual(st.conversation_id if st else "", "")
            finally:
                ref_agy.close()

            def _fake_codex(
                self_ref: CodexCliRefiner, **kw: Any
            ) -> tuple[str, str, int, str, str, tuple[int | None, int | None, int | None, int | None], int | None, int, str]:
                _ = (self_ref, kw)
                return bare_json, "thr-bare-1", 1, "gpt-6.1-terra", "low", (100, 0, 10, 0), 100, 1, "plus"

            cfg_cx = Config(
                refiner=RefinerConfig(provider="codex-cli", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            ref_cx = CodexCliRefiner(cfg_cx, env=env, runtime_dir=rt)
            try:
                with (
                    patch("agent_voice_input.refiner_codex_cli.inspect_codex_bin", return_value=("fake-codex", "")),
                    patch.object(CodexCliRefiner, "_run_app_server_session", new=_fake_codex),
                ):
                    r_cx = ref_cx.refine("把 Qdrant 加进词库", session_key="bare-s2", mode="agent")
                    self.assertEqual(r_cx.used_fallback, "asr_draft")
                    self.assertEqual(r_cx.text, "把 Qdrant 加进词库")
                    self.assertIsNone(r_cx.inline_hotwords)
                    st_cx = ref_cx._threads.get(("bare-s2", "agent"))
                    self.assertEqual(st_cx.thread_id if st_cx else "", "")
            finally:
                ref_cx.close()

    def test_recent_buffer_clear_scope_on_pure_mixed_and_preserve_on_noop(self) -> None:
        """Hotword writes clear same-scope RecentUtteranceBuffer (pure & mixed) without touching other scopes or noops."""
        from agent_voice_input.inline_hotwords import RecentUtteranceBuffer

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            (app_dir / "hotwords").mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            personal = app_dir / "hotwords" / "personal.txt"
            personal.write_text("ExistingTerm\n", encoding="utf-8")

            win_a = ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="RoomA")
            win_b = ForegroundWindow(hwnd=2, process="Slack", bundle_id="com.tinyspeck.slackmacgap", title="RoomB")
            scope_a = f"app:{normalize_app_bucket_id(process=win_a.process, bundle_id=win_a.bundle_id)}|hwnd:{win_a.hwnd}|title:{win_a.title}"
            scope_b = f"app:{normalize_app_bucket_id(process=win_b.process, bundle_id=win_b.bundle_id)}|hwnd:{win_b.hwnd}|title:{win_b.title}"
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            wav = _make_voiced_wav()

            # --- Part 1: VoiceInputDaemon (finalize_commit_slot_outcome) ---
            plat = _ScriptedPlatform(win_a)
            daemon_drafts = [
                "房间A旧错句卡夫卡",
                "房间B保留句",
                # Turn 3 (RoomA): noop add existing term -> MUST NOT clear RoomA buffer
                "把 ExistingTerm 加进词库",
                # Turn 4 (RoomA): pure_command adds NewPureTerm -> MUST clear RoomA, leave RoomB intact
                "把 NewPureTerm 加进词库",
                # Turn 5 (RoomA): seed another stale draft
                "房间A第二条旧错句",
                # Turn 6 (RoomA): mixed adds NewMixedTerm -> MUST clear stale turn 5 BEFORE recording clean turn 6
                "发给同事说方案定了，顺便把 NewMixedTerm 加进词库",
            ]
            daemon_outs = [
                "房间A旧错句卡夫卡。",
                "房间B保留句。",
                _ops_tag({"op": "add_term", "term": "ExistingTerm"}),
                _ops_tag({"op": "add_term", "term": "NewPureTerm"}),
                "房间A第二条旧错句。",
                "发给同事说方案定了。\n" + _ops_tag({"op": "add_term", "term": "NewMixedTerm"}),
            ]
            d_idx = {"n": 0}

            def _d_resp(_b: dict[str, Any]) -> str:
                txt = daemon_outs[d_idx["n"]]
                d_idx["n"] += 1
                return txt

            ref = self._make_responses_refiner(cfg, env, _d_resp)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(daemon_drafts),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            try:
                _run_daemon_turn(daemon, wav, seq_id=1, win=win_a)
                _run_daemon_turn(daemon, wav, seq_id=2, win=win_b)
                self.assertEqual(len(daemon._recent_utterances.query(mode="general", scope_key=scope_a)), 1)
                self.assertEqual(len(daemon._recent_utterances.query(mode="general", scope_key=scope_b)), 1)

                # Turn 3 noop: RoomA buffer MUST be preserved
                _run_daemon_turn(daemon, wav, seq_id=3, win=win_a)
                self.assertEqual(len(daemon._recent_utterances.query(mode="general", scope_key=scope_a)), 1)
                self.assertEqual((daemon.last_result or {}).get("inline_hotword_reasons"), ["duplicate"])

                # Turn 4 pure_command write: RoomA cleared, RoomB untouched
                _run_daemon_turn(daemon, wav, seq_id=4, win=win_a)
                self.assertEqual(daemon._recent_utterances.query(mode="general", scope_key=scope_a), ())
                self.assertEqual(len(daemon._recent_utterances.query(mode="general", scope_key=scope_b)), 1)

                # Turn 5 normal + Turn 6 mixed write: stale turn 5 gone, ONLY clean turn 6 remains
                _run_daemon_turn(daemon, wav, seq_id=5, win=win_a)
                self.assertEqual(len(daemon._recent_utterances.query(mode="general", scope_key=scope_a)), 1)
                _run_daemon_turn(daemon, wav, seq_id=6, win=win_a)
                rec_a = daemon._recent_utterances.query(mode="general", scope_key=scope_a)
                self.assertEqual(len(rec_a), 1)
                self.assertEqual(rec_a[0].final, "发给同事说方案定了。")
            finally:
                daemon.stop()
                ref.close()

            # --- Part 2: run_pipeline_once symmetry ---
            buf = RecentUtteranceBuffer()
            buf.record("单次旧句", "单次旧句", mode="general", scope_key=scope_a)
            buf.record("其他桶", "其他桶", mode="general", scope_key=scope_b)
            once_outs = [
                _ops_tag({"op": "add_term", "term": "ExistingTerm"}),  # noop
                _ops_tag({"op": "add_term", "term": "OncePureTerm"}),  # pure write -> clears scope_a
                "单次干净正文。\n" + _ops_tag({"op": "add_term", "term": "OnceMixedTerm"}),  # mixed write
            ]
            o_idx = {"n": 0}

            def _o_resp(_b: dict[str, Any]) -> str:
                txt = once_outs[o_idx["n"]]
                o_idx["n"] += 1
                return txt

            ref_once = self._make_responses_refiner(cfg, env, _o_resp)
            try:
                # Noop does NOT clear scope_a
                run_pipeline_once(
                    wav,
                    cfg=cfg,
                    asr_provider=_SeqAsr(["把 ExistingTerm 加进词库"]),
                    refiner=ref_once,
                    platform=plat,
                    origin_window=win_a,
                    deliver_fn=lambda _t, _w: PasteOutcome(True, True, "ok", "WeChat", True),
                    env=env,
                    mode="general",
                    audio_source="live",
                    runtime_dir=rt_dir,
                    recent_utterances=buf,
                )
                self.assertEqual(len(buf.query(mode="general", scope_key=scope_a)), 1)

                # Pure write clears scope_a, keeps scope_b
                run_pipeline_once(
                    wav,
                    cfg=cfg,
                    asr_provider=_SeqAsr(["把 OncePureTerm 加进词库"]),
                    refiner=ref_once,
                    platform=plat,
                    origin_window=win_a,
                    deliver_fn=lambda _t, _w: PasteOutcome(True, True, "ok", "WeChat", True),
                    env=env,
                    mode="general",
                    audio_source="live",
                    runtime_dir=rt_dir,
                    recent_utterances=buf,
                )
                self.assertEqual(buf.query(mode="general", scope_key=scope_a), ())
                self.assertEqual(len(buf.query(mode="general", scope_key=scope_b)), 1)

                # Re-seed scope_a then mixed write: clears old, records clean new
                buf.record("单次旧错句2", "单次旧错句2", mode="general", scope_key=scope_a)
                run_pipeline_once(
                    wav,
                    cfg=cfg,
                    asr_provider=_SeqAsr(["单次干净正文，把 OnceMixedTerm 加进词库"]),
                    refiner=ref_once,
                    platform=plat,
                    origin_window=win_a,
                    deliver_fn=lambda _t, _w: PasteOutcome(True, True, "ok", "WeChat", True),
                    env=env,
                    mode="general",
                    audio_source="live",
                    runtime_dir=rt_dir,
                    recent_utterances=buf,
                )
                rec_once = buf.query(mode="general", scope_key=scope_a)
                self.assertEqual(len(rec_once), 1)
                self.assertEqual(rec_once[0].final, "单次干净正文。")
            finally:
                ref_once.close()

    def test_pure_command_archive_gates_and_non_inline_empty_final_blocked(self) -> None:
        """pure_command archives under 16-field contract iff [archive] enabled; non-inline empty final stays blocked."""
        from agent_voice_input.daemon_pipeline import PipelineResult, _maybe_spawn_utterance_archive
        from agent_voice_input.audio_proc import AudioGateResult

        expected_16_keys = [
            "id",
            "ts",
            "mode",
            "agent",
            "agent_session_id",
            "duration_sec",
            "asr_provider",
            "asr_model",
            "refiner_provider",
            "refiner_model",
            "refiner_fallback",
            "draft",
            "final",
            "audio_file",
            "version",
            "build_id",
        ]
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            win = ForegroundWindow(hwnd=3, process="WeChat", bundle_id="com.tencent.xinWeChat", title="ArchChat")
            plat = _ScriptedPlatform(win)
            wav = _make_voiced_wav()

            # 1. [archive] disabled -> pure_command writes nothing to transcripts/ or audio/
            cfg_off = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                archive=ArchiveConfig(save_transcripts=False, save_audio=False),
            )
            ref_off = self._make_responses_refiner(
                cfg_off, env, lambda _b: _ops_tag({"op": "add_term", "term": "NoArchTerm"})
            )
            try:
                res_off = run_pipeline_once(
                    wav,
                    cfg=cfg_off,
                    asr_provider=_SeqAsr(["把 NoArchTerm 加进热词库"]),
                    refiner=ref_off,
                    platform=plat,
                    origin_window=win,
                    env=env,
                    mode="general",
                    audio_source="live",
                    runtime_dir=rt_dir,
                )
            finally:
                ref_off.close()
            self.assertTrue(res_off.ok)
            self.assertEqual(res_off.final_text, "")
            self.assertFalse((app_dir / "transcripts").exists())

            # 2. [archive] enabled -> run_pipeline_once pure_command writes exact 16-field JSONL with final=""
            cfg_on = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                archive=ArchiveConfig(save_transcripts=True, save_audio=False),
            )
            ref_on = self._make_responses_refiner(
                cfg_on, env, lambda _b: _ops_tag({"op": "add_term", "term": "ArchOnceTerm"})
            )
            try:
                res_on = run_pipeline_once(
                    wav,
                    cfg=cfg_on,
                    asr_provider=_SeqAsr(["把 ArchOnceTerm 加进热词库"]),
                    refiner=ref_on,
                    platform=plat,
                    origin_window=win,
                    env=env,
                    mode="general",
                    audio_source="live",
                    runtime_dir=rt_dir,
                )
            finally:
                ref_on.close()
            self.assertTrue(res_on.ok)
            tr_files = list((app_dir / "transcripts").glob("*.jsonl"))
            self.assertEqual(len(tr_files), 1)
            rows = [json.loads(ln) for ln in tr_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(list(rows[0].keys()), expected_16_keys)
            self.assertEqual(rows[0]["draft"], "把 ArchOnceTerm 加进热词库")
            self.assertEqual(rows[0]["final"], "")
            self.assertIsNone(rows[0]["audio_file"])

            # 3. selftest_wav pure_command MUST NOT archive even when [archive] is enabled
            ref_st = self._make_responses_refiner(
                cfg_on, env, lambda _b: _ops_tag({"op": "add_term", "term": "SelftestNoArch"})
            )
            try:
                run_pipeline_once(
                    wav,
                    cfg=cfg_on,
                    asr_provider=_SeqAsr(["把 SelftestNoArch 加进热词库"]),
                    refiner=ref_st,
                    platform=plat,
                    origin_window=win,
                    env=env,
                    mode="general",
                    audio_source="selftest_wav",
                    runtime_dir=rt_dir,
                )
            finally:
                ref_st.close()
            rows_after_st = [
                json.loads(ln) for ln in tr_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()
            ]
            self.assertEqual(len(rows_after_st), 1)

            # 4. Non-inline empty final_text MUST still be rejected by _maybe_spawn_utterance_archive
            st_empty = _Stage1State(
                t_total0=0.0,
                win=win,
                eff_mode="general",
                gate=AudioGateResult(
                    passed=True,
                    reason="ok",
                    wav_bytes=wav,
                    duration_sec=1.0,
                    voiced_sec=0.8,
                    rms_dbfs=-20.0,
                    gain_db=0.0,
                ),
                asr_res=AsrResult(text="空终稿测试", provider="fake", model="m", latency_ms=5),
            )
            res_non_inline_empty = PipelineResult(
                ok=True,
                seq_id=9,
                final_text="",
                asr=st_empty.asr_res,
                refined=RefinerResult(text="", provider="openai", model="gpt-test", latency_ms=5),
                gate=st_empty.gate,
                mode="general",
            )
            th_blocked = _maybe_spawn_utterance_archive(
                cfg=cfg_on,
                env=env,
                raw_wav=wav,
                st=st_empty,
                res=res_non_inline_empty,
                audio_source="live",
                archive_sink=None,
            )
            self.assertIsNone(th_blocked)

    def test_diag_inline_hotword_reasons_sparse_and_privacy_safe(self) -> None:
        """build_pipeline_summary + _sanitize_diag_record emit sparse whitelisted codes with zero term leaks."""
        from agent_voice_input.daemon_pipeline import PipelineResult
        from agent_voice_input.diagnose import _sanitize_diag_record
        from agent_voice_input.inline_hotwords import InlineHotwordApplyResult

        asr = AsrResult(text="把 SecretCanon 的别名 ai 加进词库", provider="fake", model="m", latency_ms=10)
        # 1. Clean pure_command with zero reasons -> inline_hotword_reasons omitted sparsely
        res_clean = PipelineResult(
            ok=True,
            seq_id=1,
            final_text="",
            asr=asr,
            refined=RefinerResult(
                text="",
                provider="openai",
                model="gpt-test",
                latency_ms=15,
                inline_hotwords=InlineHotwordParseResult(
                    kind="pure_command",
                    clean_body="",
                    ops=(InlineHotwordOp("add_term", "SecretCanon"),),
                    had_sentinel=True,
                    reason_codes=(),
                ),
            ),
            inline_hotwords_apply=InlineHotwordApplyResult(
                applied=True,
                changed=True,
                dry_run=False,
                added_terms=("SecretCanon",),
                reason_codes=(),
            ),
        )
        sum_clean = build_pipeline_summary(1, res_clean)
        self.assertNotIn("inline_hotword_reasons", sum_clean)

        # 2. Parse + Apply reasons merged, deduplicated, whitelisted, zero term/alias text
        res_reasons = PipelineResult(
            ok=True,
            seq_id=2,
            final_text="",
            asr=asr,
            refined=RefinerResult(
                text="",
                provider="openai",
                model="gpt-test",
                latency_ms=15,
                inline_hotwords=InlineHotwordParseResult(
                    kind="pure_command",
                    clean_body="",
                    ops=(InlineHotwordOp("add_term", "SecretCanon"),),
                    had_sentinel=True,
                    rejected_reasons=("op[1]: short_ascii_alias", "op[2]: ungrounded alias 'LeakAlias'"),
                    reason_codes=("short_ascii_alias", "ungrounded"),
                ),
            ),
            inline_hotwords_apply=InlineHotwordApplyResult(
                applied=False,
                changed=False,
                dry_run=False,
                skipped_reasons=("suppressed_term:SecretCanon", "conflict_with_alias:SecretCanon"),
                reason_codes=("suppressed", "conflict", "ungrounded"),
            ),
        )
        sum_reasons = build_pipeline_summary(2, res_reasons)
        self.assertEqual(
            sum_reasons["inline_hotword_reasons"],
            ["short_ascii_alias", "ungrounded", "suppressed", "conflict"],
        )
        san = _sanitize_diag_record(sum_reasons, lambda s: s)
        self.assertEqual(
            san["inline_hotword_reasons"],
            ["short_ascii_alias", "ungrounded", "suppressed", "conflict"],
        )
        serialized = json.dumps(san, ensure_ascii=False)
        for secret_text in ("SecretCanon", "LeakAlias", "把 SecretCanon"):
            self.assertNotIn(secret_text, serialized)

    def test_set_case_hud_state_daemon_e2e_folded_remove_add_and_zero_diag_leak(self) -> None:
        from agent_voice_input.daemon_pipeline import _inline_hotwords_toast_hud_state
        from agent_voice_input.inline_hotwords import InlineHotwordApplyResult

        # Direct HUD state helper check for updated_cases
        self.assertEqual(
            _inline_hotwords_toast_hud_state(
                InlineHotwordApplyResult(
                    applied=True,
                    changed=True,
                    dry_run=False,
                    updated_cases=(("QidianChat", "qidianchat"),),
                    toast_text="已改大小写：QidianChat→qidianchat",
                )
            ),
            "done",
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            hw_dir = app_dir / "hotwords"
            hw_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            personal = hw_dir / "personal.txt"
            personal.write_text("!QidianChat <- 起点下载 # keep\nKeepOther\n", encoding="utf-8")

            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=2),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="zh"),
            )
            win = ForegroundWindow(hwnd=7, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
            plat = _ScriptedPlatform(win)

            drafts = [
                # Turn 1: direct set_case pure command on pinned + # keep term
                "把默认词库里的起点下载改成全小写",
                # Turn 2: folded remove_term + add_term (grounded) -> safe in-place set_case + folded_remove_add
                "把默认词库里的 qidianchat 改成 QidianChat",
                # Turn 3: contradictory remove_term + set_case -> rejected conflict, anti-swallow backfills draft, no delete
                "删掉并且改大小写 QidianChat",
            ]
            asr = _SeqAsr(drafts)
            turn_idx = {"n": 0}

            def _responder(body: dict[str, Any]) -> str:
                _ = body
                i = turn_idx["n"]
                turn_idx["n"] += 1
                if i == 0:
                    return _ops_tag({"op": "set_case", "term": "qidianchat"})
                if i == 1:
                    return _ops_tag(
                        {"op": "remove_term", "term": "qidianchat"},
                        {"op": "add_term", "term": "QidianChat"},
                    )
                return _ops_tag(
                    {"op": "remove_term", "term": "QidianChat"},
                    {"op": "set_case", "term": "qidianchat"},
                )

            now_box = [2000.0]
            ref = OpenAIResponsesRefiner(
                cfg,
                env=env,
                transport=lambda req: _sse_resp(_responder(json.loads(req.body.decode("utf-8")))),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=asr,
                refiner=ref,
                runtime_dir=rt_dir,
                clock_fn=lambda: now_box[0],
            )
            wav = _make_voiced_wav()

            forbidden_plaintexts = ("QidianChat", "qidianchat", "起点下载", "已改大小写")

            def _assert_zero_leak_status_and_last_result() -> None:
                last_json = json.dumps(daemon.last_result or {}, ensure_ascii=False)
                status_json = json.dumps(daemon.handle_control({"cmd": "status"}), ensure_ascii=False)
                for forbidden in forbidden_plaintexts:
                    self.assertNotIn(forbidden, last_json)
                    self.assertNotIn(forbidden, status_json)

            # Turn 1: pure command set_case -> zero paste, HUD "done", toast shows casing change
            _run_daemon_turn(daemon, wav, seq_id=1, win=win)
            self.assertEqual(len(plat.deliver_calls), 0)
            self.assertEqual(plat.clipboard_touched, 0)
            self.assertEqual(personal.read_text(encoding="utf-8"), "!qidianchat <- 起点下载 # keep\nKeepOther\n")
            toasts = [c for c in plat.hud_calls if c.get("layer") == "toast"]
            self.assertEqual(len(toasts), 1)
            self.assertEqual(toasts[-1]["state"], "done")
            self.assertEqual(toasts[-1]["text"], "已改大小写：QidianChat→qidianchat")
            self.assertEqual((daemon.last_result or {}).get("inline_hotwords_kind"), "pure_command")
            self.assertTrue((daemon.last_result or {}).get("inline_hotwords_changed"))
            _assert_zero_leak_status_and_last_result()

            # Turn 2: folded_remove_add -> preserves !, alias, # keep; records whitelisted reason code
            now_box[0] += 7.0
            _run_daemon_turn(daemon, wav, seq_id=2, win=win)
            self.assertEqual(len(plat.deliver_calls), 0)
            self.assertEqual(personal.read_text(encoding="utf-8"), "!QidianChat <- 起点下载 # keep\nKeepOther\n")
            toasts = [c for c in plat.hud_calls if c.get("layer") == "toast"]
            self.assertEqual(len(toasts), 2)
            self.assertEqual(toasts[-1]["state"], "done")
            self.assertEqual(toasts[-1]["text"], "已改大小写：qidianchat→QidianChat")
            self.assertEqual((daemon.last_result or {}).get("inline_hotword_reasons"), ["folded_remove_add"])
            _assert_zero_leak_status_and_last_result()

            # Turn 3: conflict remove_term + set_case -> never deletes line, backfills draft,
            # emits calm non-preempting zero-term amber toast (never centered 'error')
            now_box[0] += 7.0
            _run_daemon_turn(daemon, wav, seq_id=3, win=win)
            self.assertEqual(len(plat.deliver_calls), 1)
            self.assertEqual(plat.deliver_calls[0]["text"], drafts[2])
            self.assertIn("!QidianChat <- 起点下载 # keep", personal.read_text(encoding="utf-8"))
            self.assertEqual((daemon.last_result or {}).get("inline_hotword_reasons"), ["conflict"])
            toasts = [c for c in plat.hud_calls if c.get("layer") == "toast"]
            self.assertEqual(len(toasts), 3)
            self.assertEqual(toasts[-1]["state"], "refiner_fallback")
            self.assertEqual(toasts[-1]["text"], "热词指令冲突，已跳过")
            _assert_zero_leak_status_and_last_result()

            # Zero plaintext leak in diag.jsonl and folded_remove_add never triggers INLINE_HW_REJECT
            from agent_voice_input.diagnose import diagnose_record_flags

            diag_path = rt_dir / "diag.jsonl"
            diag_text = diag_path.read_text(encoding="utf-8")
            diag_recs = [json.loads(line) for line in diag_text.splitlines() if line.strip()]
            self.assertEqual(len(diag_recs), 3)
            self.assertEqual(diagnose_record_flags(diag_recs[0], is_first_for_session=True), [])
            self.assertEqual(diagnose_record_flags(diag_recs[1], is_first_for_session=False), [])
            self.assertIn("INLINE_HW_REJECT(conflict)", diagnose_record_flags(diag_recs[2], is_first_for_session=False))
            self.assertIn("folded_remove_add", diag_text)
            self.assertIn("conflict", diag_text)
            for forbidden in (*forbidden_plaintexts, "热词指令冲突"):
                self.assertNotIn(forbidden, diag_text)

    def test_inline_hotwords_hud_severity_amber_non_centered_and_15s_terminal_protection(self) -> None:
        from agent_voice_input.daemon_pipeline import (
            _INLINE_HOTWORDS_WARNING_HUD_STATE,
            _inline_hotwords_toast_hud_state,
        )
        from agent_voice_input.hud import (
            CENTER_HUD_STATES,
            TERMINAL_FAILURE_HUD_STATES,
            hud_layer_for_state,
        )
        from agent_voice_input.inline_hotwords import InlineHotwordApplyResult

        # Chosen warning state MUST be non-centered toast and outside TERMINAL_FAILURE_HUD_STATES
        self.assertEqual(_INLINE_HOTWORDS_WARNING_HUD_STATE, "refiner_fallback")
        self.assertNotIn(_INLINE_HOTWORDS_WARNING_HUD_STATE, CENTER_HUD_STATES)
        self.assertNotIn(_INLINE_HOTWORDS_WARNING_HUD_STATE, TERMINAL_FAILURE_HUD_STATES)
        self.assertEqual(hud_layer_for_state(_INLINE_HOTWORDS_WARNING_HUD_STATE), "toast")

        # Only genuine write_error maps to "error"
        self.assertEqual(
            _inline_hotwords_toast_hud_state(
                InlineHotwordApplyResult(
                    applied=False,
                    changed=False,
                    dry_run=False,
                    error="disk full",
                    reason_codes=("write_error",),
                    toast_text="Hotwords update failed",
                )
            ),
            "error",
        )
        self.assertEqual(
            _inline_hotwords_toast_hud_state(
                InlineHotwordApplyResult(
                    applied=False,
                    changed=False,
                    dry_run=False,
                    error="disk full",
                    toast_text="Hotwords update failed",
                )
            ),
            "error",
        )

        # Clean mutations & duplicates map to "done"
        for ok_res in (
            InlineHotwordApplyResult(applied=True, changed=True, dry_run=False, added_terms=("Foo",)),
            InlineHotwordApplyResult(
                applied=True,
                changed=True,
                dry_run=False,
                added_terms=("Beta",),
                protected_items=("Pinned",),
                reason_codes=("protected",),
            ),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, duplicate_items=("Foo",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, case_unchanged_items=("foo",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, case_mismatch_items=("Foo",)),
        ):
            self.assertEqual(_inline_hotwords_toast_hud_state(ok_res), "done")

        # All pure non-fatal guardrails / skips / lock_busy / secret_blocked / not_found / rejected map to amber warning
        non_fatal_cases = (
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, protected_items=("Pin",), reason_codes=("protected",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, suppressed_items=("Blk",), reason_codes=("suppressed",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, suppress_error_items=("Bad",), reason_codes=("suppress_unreadable",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, conflict_items=("Dup",), reason_codes=("conflict",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, max_aliases_items=("Full",), reason_codes=("max_aliases",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, entry_limit_items=("Cap",), reason_codes=("entry_limit",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, reason_codes=("short_ascii_alias",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, not_found_items=("Missing",), reason_codes=("not_found",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, skipped_reasons=("lock_busy",), error="hotwords edit lock busy", reason_codes=("lock_busy",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, skipped_reasons=(SECRET_REJECTED_REASON,), reason_codes=("secret_blocked",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, reason_codes=("conflict",)),
            InlineHotwordApplyResult(applied=False, changed=False, dry_run=False, reason_codes=("ungrounded",)),
        )
        for case in non_fatal_cases:
            st = _inline_hotwords_toast_hud_state(case)
            self.assertEqual(st, "refiner_fallback", f"expected amber warning for {case}")
            self.assertNotIn(st, CENTER_HUD_STATES)

        # Active 15s centered terminal failure alert MUST NOT be preempted by non-preempting hotword amber or error toast
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            app_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            now_box = [1000.0]
            plat = _ScriptedPlatform()
            cfg = Config(
                refiner=RefinerConfig(provider="off"),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="en"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(["x"]),
                runtime_dir=rt_dir,
                clock_fn=lambda: now_box[0],
            )
            try:
                daemon._hud("error_retry", clear_main=False)
                exp_until = now_box[0] + 15.0
                plat.hud_calls.clear()
                with daemon._hud_lock:
                    daemon._emit_hud_calls_unlocked(
                        [("refiner_fallback", "Not in hotwords: Missing", 6000, "toast", False, None, 0)],
                        non_preempting=True,
                    )
                    daemon._emit_hud_calls_unlocked(
                        [("error", "Hotwords update failed", 6000, "toast", False, None, 0)],
                        non_preempting=True,
                    )
                    self.assertAlmostEqual(daemon._active_center_toast_until, exp_until, places=3)
                    self.assertAlmostEqual(daemon._active_terminal_failure_until, exp_until, places=3)
                self.assertEqual(plat.hud_calls, [])
            finally:
                daemon.stop()

    def test_bilingual_daemon_wsl_culture_cli_once_retry_and_ungrounded_amber_toast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            hw_dir = app_dir / "hotwords"
            hw_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            personal = hw_dir / "personal.txt"
            personal.write_text("!PinnedTerm\n", encoding="utf-8")
            wav_bytes = _make_voiced_wav()
            wav_path = home / "sample.wav"
            wav_path.write_bytes(wav_bytes)

            # 1. WSL _host_ui_culture controls ui.language="auto" in daemon (en-US -> English, zh-CN -> Chinese)
            class _WslCulturePlatform(_ScriptedPlatform):
                def __init__(self, culture: str) -> None:
                    super().__init__()
                    self._culture = culture

                def _host_ui_culture(self) -> str:
                    return self._culture

            cfg_auto = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="auto"),
            )
            win = ForegroundWindow(hwnd=9, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")

            # English WSL culture: not_found + ungrounded + short_ascii_alias all-rejected amber hints + pure write_error
            drafts_en = [
                "remove GhostWord from hotwords",
                "please review the login patch",
                "map ai to OpenAI in hotwords",
                "add BrokenWrite to hotwords",
            ]
            idx_en = {"n": 0}

            def _resp_en(_b: dict[str, Any]) -> str:
                i = idx_en["n"]
                idx_en["n"] += 1
                if i == 0:
                    return _ops_tag({"op": "remove_term", "term": "GhostWord"})
                if i == 1:
                    # Ungrounded remove_term -> all rejected -> kind="normal" -> anti-swallow backfills draft + amber toast
                    return _ops_tag({"op": "remove_term", "term": "HallucinatedWord"})
                if i == 2:
                    # 2-char ASCII add_alias -> rejected at parse -> kind="normal" -> anti-swallow backfills draft + amber toast
                    return _ops_tag({"op": "add_alias", "term": "OpenAI", "alias": "ai"})
                return _ops_tag({"op": "add_term", "term": "BrokenWrite"})

            plat_en = _WslCulturePlatform("en-US")
            ref_en = self._make_responses_refiner(cfg_auto, env, _resp_en)
            now_box = [3000.0]
            daemon_en = VoiceInputDaemon(
                cfg_auto,
                env=env,
                platform=plat_en,
                asr_provider=_SeqAsr(drafts_en),
                refiner=ref_en,
                runtime_dir=rt_dir,
                clock_fn=lambda: now_box[0],
            )
            try:
                _run_daemon_turn(daemon_en, wav_bytes, seq_id=1, win=win)
                toasts = [c for c in plat_en.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 1)
                self.assertEqual(toasts[-1]["state"], "refiner_fallback")
                self.assertEqual(toasts[-1]["text"], "Not in hotwords: GhostWord")

                _run_daemon_turn(daemon_en, wav_bytes, seq_id=2, win=win)
                # Anti-swallow backfilled draft pasted intact AND calm zero-term amber toast emitted
                self.assertEqual(len(plat_en.deliver_calls), 1)
                self.assertEqual(plat_en.deliver_calls[0]["text"], drafts_en[1])
                toasts = [c for c in plat_en.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 2)
                self.assertEqual(toasts[-1]["state"], "refiner_fallback")
                self.assertEqual(toasts[-1]["text"], "Hotword not found in speech — skipped")

                _run_daemon_turn(daemon_en, wav_bytes, seq_id=3, win=win)
                # All-rejected short_ascii_alias: draft pasted intact + calm zero-term amber toast
                self.assertEqual(len(plat_en.deliver_calls), 2)
                self.assertEqual(plat_en.deliver_calls[1]["text"], drafts_en[2])
                toasts = [c for c in plat_en.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 3)
                self.assertEqual(toasts[-1]["state"], "refiner_fallback")
                self.assertEqual(toasts[-1]["text"], "ASCII alias too short (min 3 chars) — skipped")

                with patch(
                    "agent_voice_input.daemon_pipeline.apply_inline_hotword_ops",
                    side_effect=OSError("disk full"),
                ):
                    _run_daemon_turn(daemon_en, wav_bytes, seq_id=4, win=win)
                toasts = [c for c in plat_en.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 4)
                self.assertEqual(toasts[-1]["state"], "error")
                self.assertEqual(toasts[-1]["text"], "Hotwords update failed")

                # Privacy audit: zero term or toast leakage in diag.jsonl / status / last_result
                diag_raw = (rt_dir / "diag.jsonl").read_text(encoding="utf-8")
                combined = "\n".join(
                    [
                        diag_raw,
                        json.dumps(daemon_en.handle_control({"cmd": "status"}), ensure_ascii=False),
                        json.dumps(daemon_en.last_result or {}, ensure_ascii=False),
                    ]
                )
                for secret_lbl in (
                    "GhostWord",
                    "HallucinatedWord",
                    "OpenAI",
                    "BrokenWrite",
                    "Not in hotwords",
                    "Hotword not found in speech",
                    "ASCII alias too short",
                    "Hotwords update failed",
                ):
                    self.assertNotIn(secret_lbl, combined)
            finally:
                daemon_en.stop()
                ref_en.close()

            # Chinese WSL culture: resolves "zh" even without POSIX LANG (protected + short_ascii_alias)
            zh_idx = {"n": 0}

            def _resp_zh(_b: dict[str, Any]) -> str:
                i = zh_idx["n"]
                zh_idx["n"] += 1
                if i == 0:
                    return _ops_tag({"op": "remove_term", "term": "PinnedTerm"})
                return _ops_tag({"op": "add_alias", "term": "OpenAI", "alias": "ai"})

            plat_zh = _WslCulturePlatform("zh-CN")
            ref_zh = self._make_responses_refiner(cfg_auto, env, _resp_zh)
            daemon_zh = VoiceInputDaemon(
                cfg_auto,
                env=env,
                platform=plat_zh,
                asr_provider=_SeqAsr(["从词库删掉 PinnedTerm", "把 ai 映射到 OpenAI 加进词库"]),
                refiner=ref_zh,
                runtime_dir=rt_dir,
            )
            try:
                _run_daemon_turn(daemon_zh, wav_bytes, seq_id=1, win=win)
                toasts_zh = [c for c in plat_zh.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_zh), 1)
                self.assertEqual(toasts_zh[-1]["state"], "refiner_fallback")
                self.assertEqual(toasts_zh[-1]["text"], "受保护未删(!/#keep)：PinnedTerm")

                _run_daemon_turn(daemon_zh, wav_bytes, seq_id=2, win=win)
                toasts_zh = [c for c in plat_zh.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_zh), 2)
                self.assertEqual(toasts_zh[-1]["state"], "refiner_fallback")
                self.assertEqual(toasts_zh[-1]["text"], "英文别名过短（需至少 3 字符），已跳过")
            finally:
                daemon_zh.stop()
                ref_zh.close()

            # 2. cli_run once & retry emit bilingual [hotwords] on stderr with unchanged stdout & exit code
            #    Include DISPLAY=":99" in isolated env so native Linux CI never short-circuits as headless.
            cli_env = {**env, "DISPLAY": ":99"}
            for lang_code, exp_preview_prefix, exp_live_text in (
                ("en", "[hotwords] [Preview] Will add to hotwords: CliBiTerm", "[hotwords] Added to hotwords: CliBiTerm"),
                ("zh", "[hotwords] [预览] 将加入热词：CliBiTerm", "[hotwords] 已加入热词：CliBiTerm"),
            ):
                personal.write_text("!PinnedTerm\n", encoding="utf-8")
                cfg_cli = Config(
                    refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                    hotwords=HotwordsConfig(inline_commands=True),
                    ui=UiConfig(language=lang_code),
                )
                ref_cli = self._make_responses_refiner(
                    cfg_cli,
                    cli_env,
                    lambda _b: _ops_tag({"op": "add_term", "term": "CliBiTerm"}),
                )
                try:
                    # once --dry-run (preview)
                    res_once = run_pipeline_once(
                        wav_bytes,
                        cfg=cfg_cli,
                        tracker=SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=home / "no_proc"),
                        platform=plat_en,
                        asr_provider=_SeqAsr(["add CliBiTerm to hotwords"]),
                        refiner=ref_cli,
                        dry_run=True,
                        env=cli_env,
                        mode="general",
                    )
                    out_b, err_b = io.StringIO(), io.StringIO()
                    with (
                        patch("agent_voice_input.daemon_pipeline.run_pipeline_once", return_value=res_once),
                        patch("agent_voice_input.daemon.create_platform", return_value=plat_en),
                        contextlib.redirect_stdout(out_b),
                        contextlib.redirect_stderr(err_b),
                    ):
                        rc = cli_run._run_wav_or_live(
                            wav_file=wav_path,
                            audio_source="file",
                            duration=2.0,
                            dry_run=True,
                            title=None,
                            cfg=cfg_cli,
                            env=cli_env,
                        )
                    self.assertEqual(rc, 0)
                    self.assertEqual(out_b.getvalue(), "")
                    self.assertIn(exp_preview_prefix, err_b.getvalue())

                    # retry clipboard_only=True: body printed to stdout, bilingual [hotwords] & copy notice on stderr
                    personal.write_text("!PinnedTerm\n", encoding="utf-8")
                    ref_mix = self._make_responses_refiner(
                        cfg_cli,
                        cli_env,
                        lambda _b: "Deploy the patch.\n" + _ops_tag({"op": "add_term", "term": "CliBiTerm"}),
                    )
                    try:
                        res_retry = run_pipeline_once(
                            wav_bytes,
                            cfg=cfg_cli,
                            tracker=SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=home / "no_proc"),
                            platform=plat_en,
                            asr_provider=_SeqAsr(["Deploy the patch, add CliBiTerm to hotwords"]),
                            refiner=ref_mix,
                            dry_run=False,
                            clipboard_only=True,
                            audio_source="retry",
                            env=cli_env,
                            mode="general",
                        )
                    finally:
                        ref_mix.close()
                    self.assertIsNotNone(res_retry.paste)
                    self.assertFalse(res_retry.paste.pasted)
                    self.assertTrue(res_retry.paste.clipboard)
                    out_r, err_r = io.StringIO(), io.StringIO()
                    with (
                        patch("agent_voice_input.daemon_pipeline.run_pipeline_once", return_value=res_retry),
                        patch("agent_voice_input.daemon.create_platform", return_value=plat_en),
                        contextlib.redirect_stdout(out_r),
                        contextlib.redirect_stderr(err_r),
                    ):
                        rc_r = cli_run._run_wav_or_live(
                            wav_file=wav_path,
                            audio_source="retry",
                            duration=0.0,
                            dry_run=False,
                            title=None,
                            cfg=cfg_cli,
                            env=cli_env,
                            suppress_stdout_on_paste=True,
                            clipboard_only=True,
                        )
                    self.assertEqual(rc_r, 0)
                    self.assertEqual(out_r.getvalue().strip(), "Deploy the patch.")
                    self.assertIn(exp_live_text, err_r.getvalue())
                    self.assertIn("copied to clipboard", err_r.getvalue())

                    # retry --paste (clipboard_only=False, pasted=True): stdout suppressed, [hotwords] on stderr
                    personal.write_text("!PinnedTerm\n", encoding="utf-8")
                    ref_paste = self._make_responses_refiner(
                        cfg_cli,
                        cli_env,
                        lambda _b: "Deploy the patch.\n" + _ops_tag({"op": "add_term", "term": "CliBiTerm"}),
                    )
                    try:
                        res_paste = run_pipeline_once(
                            wav_bytes,
                            cfg=cfg_cli,
                            tracker=SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=home / "no_proc"),
                            platform=plat_en,
                            asr_provider=_SeqAsr(["Deploy the patch, add CliBiTerm to hotwords"]),
                            refiner=ref_paste,
                            dry_run=False,
                            clipboard_only=False,
                            audio_source="retry",
                            env=cli_env,
                            mode="general",
                        )
                    finally:
                        ref_paste.close()
                    self.assertIsNotNone(res_paste.paste)
                    self.assertTrue(res_paste.paste.pasted)
                    out_p, err_p = io.StringIO(), io.StringIO()
                    with (
                        patch("agent_voice_input.daemon_pipeline.run_pipeline_once", return_value=res_paste),
                        patch("agent_voice_input.daemon.create_platform", return_value=plat_en),
                        contextlib.redirect_stdout(out_p),
                        contextlib.redirect_stderr(err_p),
                    ):
                        rc_p = cli_run._run_wav_or_live(
                            wav_file=wav_path,
                            audio_source="retry",
                            duration=0.0,
                            dry_run=False,
                            title=None,
                            cfg=cfg_cli,
                            env=cli_env,
                            suppress_stdout_on_paste=True,
                            clipboard_only=False,
                        )
                    self.assertEqual(rc_p, 0)
                    self.assertEqual(out_p.getvalue(), "")
                    self.assertIn(exp_live_text, err_p.getvalue())
                    self.assertIn("pasted (", err_p.getvalue())
                finally:
                    ref_cli.close()

    def test_copied_toast_not_overwritten_by_rejected_hotword_toast_under_concurrent_recording(self) -> None:
        from agent_voice_input.daemon_pipeline import _should_emit_inline_hotwords_toast
        from agent_voice_input.inline_hotwords import InlineHotwordApplyResult

        # Direct helper gate: copied owning toast slot suppresses secondary hotword toast
        sample_apply = InlineHotwordApplyResult(
            applied=False,
            changed=False,
            dry_run=False,
            toast_text="Hotword not found in speech — skipped",
            reason_codes=("ungrounded",),
        )
        self.assertTrue(_should_emit_inline_hotwords_toast(sample_apply, hud_st="copied", delivery_owns_toast=False))
        self.assertFalse(_should_emit_inline_hotwords_toast(sample_apply, hud_st="copied", delivery_owns_toast=True))

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            (app_dir / "hotwords").mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            wav_bytes = _make_voiced_wav()
            win = ForegroundWindow(hwnd=11, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")

            class _FocusSwitchedPlatform(_ScriptedPlatform):
                def deliver_text(self, text: str, **kw: Any) -> PasteOutcome:
                    self.deliver_calls.append({"text": text, **kw})
                    self.clipboard_touched += 1
                    return PasteOutcome(False, True, "focus_changed", "Safari", False)

            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="en"),
            )
            plat = _FocusSwitchedPlatform(win)
            ref = self._make_responses_refiner(
                cfg,
                env,
                lambda _b: _ops_tag({"op": "remove_term", "term": "HallucinatedWord"}),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr(["please check the build status"]),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            try:
                # Case 1: Concurrent recording active -> copied lands on Toast layer -> hotword toast suppressed
                with daemon._commit_cv:
                    daemon._recording_active = True
                _run_daemon_turn(daemon, wav_bytes, seq_id=1, win=win)
                toasts_conc = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_conc), 1)
                self.assertEqual(toasts_conc[0]["state"], "copied")

                # Case 2: Main HUD idle (no concurrent recording) -> copied stays on main HUD -> hotword toast allowed
                plat.hud_calls.clear()
                with daemon._commit_cv:
                    daemon._recording_active = False
                _run_daemon_turn(daemon, wav_bytes, seq_id=2, win=win)
                toasts_idle = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_idle), 1)
                self.assertEqual(toasts_idle[0]["state"], "refiner_fallback")
                self.assertEqual(toasts_idle[0]["text"], "Hotword not found in speech — skipped")
                main_copied = [c for c in plat.hud_calls if c.get("state") == "copied" and c.get("layer") != "toast"]
                self.assertEqual(len(main_copied), 1)
            finally:
                daemon.stop()
                ref.close()

    def test_mixed_batch_parse_reject_with_duplicate_emits_amber_hint_and_preserves_done_on_mutation(self) -> None:
        from agent_voice_input.daemon_pipeline import (
            _inline_hotwords_toast_hud_state,
        )
        from agent_voice_input.inline_hotwords import (
            InlineHotwordApplyResult,
            format_inline_hotwords_toast,
        )

        # Direct HUD state & empty-base helper checks
        self.assertEqual(
            _inline_hotwords_toast_hud_state(
                InlineHotwordApplyResult(
                    applied=False,
                    changed=False,
                    dry_run=False,
                    duplicate_items=("FooBar",),
                    reason_codes=("duplicate", "short_ascii_alias"),
                )
            ),
            "refiner_fallback",
        )
        self.assertEqual(
            _inline_hotwords_toast_hud_state(
                InlineHotwordApplyResult(
                    applied=True,
                    changed=True,
                    dry_run=False,
                    added_terms=("BrandNewTerm",),
                    reason_codes=("short_ascii_alias",),
                )
            ),
            "done",
        )
        self.assertEqual(
            format_inline_hotwords_toast(
                InlineHotwordApplyResult(
                    applied=False,
                    changed=False,
                    dry_run=True,
                    parse_reject_reason_codes=("short_ascii_alias",),
                ),
                lang="zh",
            ),
            "[预览] 英文别名过短（需至少 3 字符），已跳过",
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            hw_dir = app_dir / "hotwords"
            hw_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            long_existing = "LongExistingCanonicalTermIdentifierName123456789"  # 48 chars
            personal = hw_dir / "personal.txt"
            personal.write_text(f"FooBar\n{long_existing}\n", encoding="utf-8")
            wav_bytes = _make_voiced_wav()
            win = ForegroundWindow(hwnd=12, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")

            drafts_zh = [
                "把 ai 映射到 Alpha 并把 FooBar 加进热词库",
                f"把 ai 映射到 Alpha 并把 {long_existing} 加进热词库",
                "把 ai 映射到 Alpha 并把 BrandNewTerm 加进热词库",
                f"把 ai 映射到 Alpha 并把 {'B' * 48} 加进热词库",
            ]
            idx_zh = {"n": 0}

            def _resp_zh(_b: dict[str, Any]) -> str:
                i = idx_zh["n"]
                idx_zh["n"] += 1
                if i == 0:
                    return _ops_tag(
                        {"op": "add_alias", "term": "Alpha", "alias": "ai"},
                        {"op": "add_term", "term": "FooBar"},
                    )
                if i == 1:
                    return _ops_tag(
                        {"op": "add_alias", "term": "Alpha", "alias": "ai"},
                        {"op": "add_term", "term": long_existing},
                    )
                if i == 2:
                    return _ops_tag(
                        {"op": "add_alias", "term": "Alpha", "alias": "ai"},
                        {"op": "add_term", "term": "BrandNewTerm"},
                    )
                return _ops_tag(
                    {"op": "add_alias", "term": "Alpha", "alias": "ai"},
                    {"op": "add_term", "term": "B" * 48},
                )

            cfg_zh = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="zh"),
            )
            plat_zh = _ScriptedPlatform(win)
            ref_zh = self._make_responses_refiner(cfg_zh, env, _resp_zh)
            now_box = [4000.0]
            daemon_zh = VoiceInputDaemon(
                cfg_zh,
                env=env,
                platform=plat_zh,
                asr_provider=_SeqAsr(drafts_zh),
                refiner=ref_zh,
                runtime_dir=rt_dir,
                clock_fn=lambda: now_box[0],
            )
            try:
                # Turn 1: Alpha <- ai (parse-rejected) + existing FooBar (duplicate) -> amber toast + zero-term hint
                _run_daemon_turn(daemon_zh, wav_bytes, seq_id=1, win=win)
                self.assertEqual(len(plat_zh.deliver_calls), 0)
                toasts = [c for c in plat_zh.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 1)
                self.assertEqual(toasts[-1]["state"], "refiner_fallback")
                self.assertEqual(
                    toasts[-1]["text"],
                    "已在词库中：FooBar；英文别名过短（需至少 3 字符），已跳过",
                )
                self.assertEqual(
                    format_inline_hotwords_toast(
                        InlineHotwordApplyResult(
                            applied=False,
                            changed=False,
                            dry_run=False,
                            duplicate_items=("FooBar",),
                            reason_codes=("duplicate", "short_ascii_alias"),
                            parse_reject_reason_codes=("short_ascii_alias",),
                        ),
                        lang="zh",
                    ),
                    toasts[-1]["text"],
                )
                self.assertLessEqual(len(toasts[-1]["text"]), 60)
                self.assertEqual(
                    (daemon_zh.last_result or {}).get("inline_hotword_reasons"),
                    ["short_ascii_alias", "duplicate"],
                )

                # Turn 2: oversized existing duplicate + short_ascii_alias -> stays <= 60 and keeps full hint
                now_box[0] += 7.0
                _run_daemon_turn(daemon_zh, wav_bytes, seq_id=2, win=win)
                toasts = [c for c in plat_zh.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 2)
                self.assertEqual(toasts[-1]["state"], "refiner_fallback")
                self.assertLessEqual(len(toasts[-1]["text"]), 60)
                self.assertTrue(
                    toasts[-1]["text"].endswith("；英文别名过短（需至少 3 字符），已跳过")
                )

                # Turn 3: successful mutation + short_ascii_alias -> stays green "done" and appends hint within budget
                now_box[0] += 7.0
                _run_daemon_turn(daemon_zh, wav_bytes, seq_id=3, win=win)
                self.assertIn("BrandNewTerm", personal.read_text(encoding="utf-8"))
                toasts = [c for c in plat_zh.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 3)
                self.assertEqual(toasts[-1]["state"], "done")
                self.assertEqual(
                    toasts[-1]["text"],
                    "已加入热词：BrandNewTerm；英文别名过短（需至少 3 字符），已跳过",
                )

                # Turn 4: oversized mutation + short_ascii_alias -> keeps mutation intact without chopping
                now_box[0] += 7.0
                _run_daemon_turn(daemon_zh, wav_bytes, seq_id=4, win=win)
                toasts = [c for c in plat_zh.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 4)
                self.assertEqual(toasts[-1]["state"], "done")
                self.assertEqual(toasts[-1]["text"], f"已加入热词：{'B' * 48}")

                # Privacy audit: zero term or toast text leakage in diag.jsonl / status / last_result
                combined = "\n".join(
                    [
                        (rt_dir / "diag.jsonl").read_text(encoding="utf-8"),
                        json.dumps(daemon_zh.handle_control({"cmd": "status"}), ensure_ascii=False),
                        json.dumps(daemon_zh.last_result or {}, ensure_ascii=False),
                    ]
                )
                for secret_lbl in (
                    "FooBar",
                    "Alpha",
                    "BrandNewTerm",
                    long_existing,
                    "英文别名过短",
                    "已在词库中",
                ):
                    self.assertNotIn(secret_lbl, combined)
            finally:
                daemon_zh.stop()
                ref_zh.close()

            # English variant: Alpha <- ai + existing FooBar -> amber toast within 90-char budget
            cfg_en = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="en"),
            )
            plat_en = _ScriptedPlatform(win)
            ref_en = self._make_responses_refiner(
                cfg_en,
                env,
                lambda _b: _ops_tag(
                    {"op": "add_alias", "term": "Alpha", "alias": "ai"},
                    {"op": "add_term", "term": "FooBar"},
                ),
            )
            daemon_en = VoiceInputDaemon(
                cfg_en,
                env=env,
                platform=plat_en,
                asr_provider=_SeqAsr(["map ai to Alpha and add FooBar to hotwords"]),
                refiner=ref_en,
                runtime_dir=rt_dir,
            )
            try:
                _run_daemon_turn(daemon_en, wav_bytes, seq_id=1, win=win)
                toasts_en = [c for c in plat_en.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts_en), 1)
                self.assertEqual(toasts_en[-1]["state"], "refiner_fallback")
                self.assertEqual(
                    toasts_en[-1]["text"],
                    "Already in hotwords: FooBar; ASCII alias too short (min 3 chars) — skipped",
                )
                self.assertLessEqual(len(toasts_en[-1]["text"]), 90)
            finally:
                daemon_en.stop()
                ref_en.close()

    def test_dual_stage_conflict_toast_rerender_consistency(self) -> None:
        """Parse-stage conflict + apply-stage conflict preserve identical toast on re-render."""
        from agent_voice_input.daemon_pipeline import _apply_inline_hotwords_outcome
        from agent_voice_input.inline_hotwords import (
            format_inline_hotwords_toast,
            strip_and_parse_inline_hotwords,
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = _env_for_home(home)
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            hw_dir = app_dir / "hotwords"
            hw_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)
            personal = hw_dir / "personal.txt"
            personal.write_text("Other <- Baz\nFooBar\n", encoding="utf-8")

            raw_output = _ops_tag(
                {"op": "remove_term", "term": "FooBar"},
                {"op": "add_alias", "term": "FooBar", "alias": "富吧"},
                {"op": "add_term", "term": "Baz"},
            )
            draft = "把 FooBar 删除同时加别名 富吧，再把 Baz 加进热词库"
            parsed = strip_and_parse_inline_hotwords(raw_output, draft=draft)
            self.assertEqual(parsed.kind, "pure_command")
            self.assertEqual(parsed.reason_codes, ("conflict",))

            # Direct pipeline helper verification in both zh and en
            for lang, expected_toast in (
                ("zh", "别名/词条冲突未改：Baz；热词指令冲突，已跳过"),
                ("en", "Conflict, skipped: Baz; Conflicting hotword command — skipped"),
            ):
                res = _apply_inline_hotwords_outcome(
                    parsed,
                    env=env,
                    dry_run=False,
                    draft=draft,
                    lang=lang,
                )
                assert res is not None
                self.assertFalse(res.changed)
                self.assertEqual(res.conflict_items, ("Baz",))
                self.assertEqual(res.parse_reject_reason_codes, ("conflict",))
                self.assertEqual(res.reason_codes, ("conflict",))
                self.assertEqual(res.toast_text, expected_toast)
                self.assertEqual(res.toast_text, format_inline_hotwords_toast(res, lang=lang))

            # End-to-end daemon turn verification + privacy audit
            wav_bytes = _make_voiced_wav()
            win = ForegroundWindow(hwnd=13, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")
            cfg = Config(
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
                ui=UiConfig(language="zh"),
            )
            plat = _ScriptedPlatform(win)
            ref = self._make_responses_refiner(cfg, env, lambda _b: raw_output)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=_SeqAsr([draft]),
                refiner=ref,
                runtime_dir=rt_dir,
            )
            try:
                _run_daemon_turn(daemon, wav_bytes, seq_id=1, win=win)
                toasts = [c for c in plat.hud_calls if c.get("layer") == "toast"]
                self.assertEqual(len(toasts), 1)
                self.assertEqual(toasts[0]["state"], "refiner_fallback")
                self.assertEqual(
                    toasts[0]["text"],
                    "别名/词条冲突未改：Baz；热词指令冲突，已跳过",
                )
                self.assertEqual(
                    (daemon.last_result or {}).get("inline_hotword_reasons"),
                    ["conflict"],
                )
                combined = "\n".join(
                    [
                        (rt_dir / "diag.jsonl").read_text(encoding="utf-8"),
                        json.dumps(daemon.handle_control({"cmd": "status"}), ensure_ascii=False),
                        json.dumps(daemon.last_result or {}, ensure_ascii=False),
                    ]
                )
                for secret_lbl in ("FooBar", "富吧", "Baz", "Other", "热词指令冲突", "别名/词条冲突未改"):
                    self.assertNotIn(secret_lbl, combined)
            finally:
                daemon.stop()
                ref.close()

    def test_personal_hotwords_hot_reload_multi_turn_stage1_stage2_and_cache_stability(self) -> None:
        """G1: Multi-turn daemon journey verifying personal.txt hot-reload via inline edit & external os.utime advance,
        real OpenRouter Stage 1 ``keyterms`` projection (``project_stage1_hotwords``), and hotwords cache reuse.
        """
        from agent_voice_input import hotwords as hw_mod
        from agent_voice_input.asr_providers import OpenRouterASRProvider

        with tempfile.TemporaryDirectory(prefix="avi-g1-hw-reload-") as td:
            home = Path(td)
            env = {
                **_env_for_home(home),
                "OPENROUTER_API_KEY": "dummy-or-key",
            }
            app_dir = Path(env["AGENT_VOICE_INPUT_HOME"])
            rt_dir = Path(env["AGENT_VOICE_INPUT_RUNTIME_DIR"])
            hw_dir = app_dir / "hotwords"
            hw_dir.mkdir(parents=True, exist_ok=True)
            rt_dir.mkdir(parents=True, exist_ok=True)

            personal = hw_dir / "personal.txt"
            personal.write_text("InitialTermAlpha <- 初始阿尔法\n", encoding="utf-8")
            cache_key = hw_mod._hotwords_cache_key(personal)

            captured_asr_keyterms: list[tuple[str, ...]] = []
            captured_stage2_vocab_blocks: list[str] = []
            drafts = [
                "turn one normal speech",
                "turn two unchanged hotwords",
                "把 VoiceAddedTerm 加到热词库",
                "turn four after inline add",
                "turn five after external edit",
            ]
            asr_idx = {"n": 0}

            def _asr_transport(req: HttpRequest) -> HttpResponse:
                body = json.loads(req.body.decode("utf-8"))
                raw_kt = body.get("keyterms")
                captured_asr_keyterms.append(
                    tuple(str(x) for x in raw_kt) if isinstance(raw_kt, list) else ()
                )
                i = asr_idx["n"]
                asr_idx["n"] += 1
                text = drafts[min(i, len(drafts) - 1)]
                return HttpResponse(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps({"text": text}, ensure_ascii=False).encode("utf-8"),
                )

            turn_idx = {"n": 0}

            def _extract_block0_vocab(body: dict[str, Any]) -> str:
                for msg in body.get("input") or []:
                    if not isinstance(msg, dict) or msg.get("role") != "developer":
                        continue
                    content = msg.get("content")
                    if isinstance(content, str) and "<vocabulary_hints" in content:
                        return content
                    if isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict):
                                txt = str(part.get("text") or "")
                                if "<vocabulary_hints" in txt:
                                    return txt
                return ""

            def _responder(body: dict[str, Any]) -> str:
                captured_stage2_vocab_blocks.append(_extract_block0_vocab(body))
                i = turn_idx["n"]
                turn_idx["n"] += 1
                if i == 2:
                    return _ops_tag({"op": "add_term", "term": "VoiceAddedTerm"})
                return f"refined-turn-{i + 1}"

            cfg = Config(
                asr=AsrConfig(provider="openrouter", max_retries=1, timeout_sec=15.0),
                refiner=RefinerConfig(provider="openai", api="responses", max_retries=1),
                hotwords=HotwordsConfig(inline_commands=True),
            )
            creds = resolve_credentials(cfg, env)
            win = ForegroundWindow(hwnd=11, process="Notes", bundle_id="com.apple.Notes", title="Scratch")
            plat = _ScriptedPlatform(win)
            asr = OpenRouterASRProvider(
                cfg,
                creds,
                env=env,
                transport=_asr_transport,
            )
            ref = self._make_responses_refiner(cfg, env, _responder)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=plat,
                asr_provider=asr,
                refiner=ref,
                runtime_dir=rt_dir,
            )
            wav = _make_voiced_wav()
            try:
                with (
                    patch(
                        "agent_voice_input.asr_providers._prepare_openrouter_stt_audio",
                        return_value=(b"RIFF", "wav"),
                    ),
                    patch.object(
                        hw_mod,
                        "_parse_hotwords_core",
                        wraps=hw_mod._parse_hotwords_core,
                    ) as parse_spy,
                ):
                    # Turn 1: initial personal.txt projected via real OpenRouter project_stage1_hotwords() -> JSON keyterms & Stage 2 Block 0
                    _run_daemon_turn(daemon, wav, seq_id=1, win=win)
                    parse_after_t1 = parse_spy.call_count
                    self.assertEqual(parse_after_t1, 1)
                    cached_t1 = hw_mod._HOTWORDS_CACHE.get(cache_key)
                    self.assertIsNotNone(cached_t1)
                    table_t1 = cached_t1[1]  # type: ignore[index]
                    self.assertIn("InitialTermAlpha", captured_asr_keyterms[0])
                    self.assertNotIn("VoiceAddedTerm", captured_asr_keyterms[0])
                    self.assertNotIn("ExternalReloadTerm", captured_asr_keyterms[0])
                    self.assertIn("InitialTermAlpha (ASR has misheard as: 初始阿尔法)", captured_stage2_vocab_blocks[0])

                    # Turn 2: unchanged personal.txt hits hotwords cache (zero re-parse + same cached table object)
                    # and keeps byte-identical Block 0 & Stage 1 keyterms
                    _run_daemon_turn(daemon, wav, seq_id=2, win=win)
                    self.assertEqual(parse_spy.call_count, parse_after_t1)
                    cached_t2 = hw_mod._HOTWORDS_CACHE.get(cache_key)
                    self.assertIsNotNone(cached_t2)
                    self.assertIs(cached_t2[1], table_t1)  # type: ignore[index]
                    self.assertEqual(captured_stage2_vocab_blocks[1], captured_stage2_vocab_blocks[0])
                    self.assertEqual(captured_asr_keyterms[1], captured_asr_keyterms[0])

                    # Turn 3: inline voice command atomically adds VoiceAddedTerm to personal.txt & invalidates cache
                    _run_daemon_turn(daemon, wav, seq_id=3, win=win)
                    self.assertIn("VoiceAddedTerm", personal.read_text(encoding="utf-8"))
                    parse_after_t3 = parse_spy.call_count

                    # Turn 4: next turn re-parses and projects VoiceAddedTerm into real OpenRouter keyterms & Stage 2 Block 0
                    _run_daemon_turn(daemon, wav, seq_id=4, win=win)
                    parse_after_t4 = parse_spy.call_count
                    self.assertGreater(parse_after_t4, parse_after_t3)
                    cached_t4 = hw_mod._HOTWORDS_CACHE.get(cache_key)
                    self.assertIsNotNone(cached_t4)
                    table_t4 = cached_t4[1]  # type: ignore[index]
                    self.assertIsNot(table_t4, table_t1)
                    self.assertIn("VoiceAddedTerm", captured_asr_keyterms[3])
                    self.assertIn("InitialTermAlpha", captured_asr_keyterms[3])
                    self.assertIn("VoiceAddedTerm", captured_stage2_vocab_blocks[3])
                    self.assertIn("InitialTermAlpha (ASR has misheard as: 初始阿尔法)", captured_stage2_vocab_blocks[3])

                    # External edit to personal.txt + explicit os.utime advance (zero sleep)
                    updated_content = (
                        personal.read_text(encoding="utf-8").rstrip("\n")
                        + "\nExternalReloadTerm <- 外部热载词\n"
                    )
                    prev_mtime = personal.stat().st_mtime
                    personal.write_text(updated_content, encoding="utf-8")
                    bumped_mtime = prev_mtime + 10.0
                    os.utime(personal, (bumped_mtime, bumped_mtime))

                    # Turn 5: daemon re-parses personal.txt and syncs Stage 1 keyterms & Block 0
                    _run_daemon_turn(daemon, wav, seq_id=5, win=win)
                    self.assertEqual(parse_spy.call_count, parse_after_t4 + 1)
                    cached_t5 = hw_mod._HOTWORDS_CACHE.get(cache_key)
                    self.assertIsNotNone(cached_t5)
                    self.assertIsNot(cached_t5[1], table_t4)  # type: ignore[index]
                    self.assertIn("ExternalReloadTerm", captured_asr_keyterms[4])
                    self.assertIn("VoiceAddedTerm", captured_asr_keyterms[4])
                    self.assertIn("InitialTermAlpha", captured_asr_keyterms[4])
                    self.assertIn("ExternalReloadTerm (ASR has misheard as: 外部热载词)", captured_stage2_vocab_blocks[4])
                    self.assertIn("VoiceAddedTerm", captured_stage2_vocab_blocks[4])
                    self.assertIn("InitialTermAlpha (ASR has misheard as: 初始阿尔法)", captured_stage2_vocab_blocks[4])

                st_resp = daemon.handle_control({"cmd": "status"})
                hw_st = st_resp.get("hotwords") or {}
                self.assertEqual(hw_st.get("total"), 3)
                self.assertEqual(hw_st.get("kept"), 3)
            finally:
                daemon.stop()
                ref.close()


if __name__ == "__main__":
    unittest.main()
