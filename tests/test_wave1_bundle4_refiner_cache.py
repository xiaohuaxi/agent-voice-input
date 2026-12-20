"""Unit tests for Wave 1 Bundle 4: prompts, tag-safety, protocol echo fallback, cache keys, and Codex URL lock."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import uuid

from agent_voice_input import cli as cli_mod
from agent_voice_input import cli_ping as cli_ping_mod
from agent_voice_input.config import (
    Config,
    ConfigError,
    RefinerConfig,
    is_forbidden_chatgpt_backend_api_url,
    resolve_credentials,
)
from agent_voice_input.http_transport import HttpRequest, HttpResponse
from agent_voice_input.llm_common import AsrResult, openrouter_cache_breakpoints
from agent_voice_input.prompts import (
    CODEX_NO_TOOLS_NOTE,
    DICTATION_GOAL_AND_RULES,
    GENERAL_MODE_GUIDANCE,
    REFINER_GENERAL_SYSTEM_PROMPT,
    REFINER_HEADER,
    REFINER_SYSTEM_PROMPT,
    REFINER_TASK_REMINDER,
    SINGLE_HOP_GENERAL_SYSTEM_PROMPT,
    SINGLE_HOP_HEADER,
    SINGLE_HOP_OUTPUT_LINE,
    SINGLE_HOP_SYSTEM_PROMPT,
    SINGLE_HOP_TASK_REMINDER,
)
from agent_voice_input._remote_probe import _neutralize_reserved_boundary_tags
from agent_voice_input.refiner import GeminiRefiner, OpenAICompatibleRefiner, _build_gemini_contents
from agent_voice_input.refiner_agy import AgyRefiner, _compute_agy_context_delta
from agent_voice_input.refiner_core import (
    NoopRefiner,
    _fallback_result,
    _is_forbidden_chatgpt_backend_api_url,
    _is_protocol_block_echo,
    _is_strict_official_openai_responses_url,
    build_final_refiner_block,
    format_prior_session_reference_chunk,
    format_session_reference_chunk,
    format_workspace_git_block,
    resolve_refiner_prompt,
)
from agent_voice_input.refiner_responses import (
    OpenAIResponsesRefiner,
    _InstanceKeepAlivePool,
)


def _write_chatgpt_oauth_store(app_home: Path, *, access_token: str = "oauth-tok-bundle4-1", account_sub: str = "sub-bundle4-1") -> Path:
    import os
    import time
    from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION

    auth_dir = app_home / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(auth_dir, 0o700)
    store_path = auth_dir / STORE_FILENAME
    store_path.write_text(
        json.dumps(
            {
                "version": STORE_VERSION,
                "active_profile": "default",
                "profiles": {
                    "default": {
                        "client_id": "oaiapp_bundle4_1234",
                        "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                        "status": "connected",
                        "access_token": access_token,
                        "refresh_token": "rt-bundle4-1",
                        "token_type": "Bearer",
                        "scope": f"openid profile offline_access {REQUIRED_SCOPE}",
                        "expires_at": int(time.time()) + 3600,
                        "earliest_refresh_at": int(time.time()) + 1800,
                        "obtained_at": int(time.time()),
                        "refreshed_at": int(time.time()),
                        "account_sub": account_sub,
                        "account_email": "alice@example.com",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    os.chmod(store_path, 0o600)
    if os.name == "nt":
        from agent_voice_input.openai_oauth import _win32_harden_private_dacl

        _win32_harden_private_dacl(auth_dir, is_dir=True)
        _win32_harden_private_dacl(store_path, is_dir=False)
    return auth_dir


class TestBundle4PromptsContract(unittest.TestCase):
    def test_4_1_shared_and_single_hop_prompt_additions(self) -> None:
        # 1. A-not-A question protection across all 4 system prompts
        for prompt in (
            REFINER_SYSTEM_PROMPT,
            REFINER_GENERAL_SYSTEM_PROMPT,
            SINGLE_HOP_SYSTEM_PROMPT,
            SINGLE_HOP_GENERAL_SYSTEM_PROMPT,
        ):
            self.assertIn("是不是 / 有没有 / 能不能", prompt)
            self.assertIn("看一下额度是不是充足", prompt)
            self.assertIn("NOT stutters or accidental repeats", prompt)
            self.assertIn("NEVER let facts in reference blocks answer a question", prompt)

            # 2. Chinese proper nouns stay Chinese unless explicitly mapped as alias in <vocabulary_hints>
            self.assertIn("豆包", prompt)
            self.assertIn("千问", prompt)
            self.assertIn("Qwen (ASR has misheard as: 千问)", prompt)
            self.assertIn("counts as a spelling correction and takes priority over keeping the Chinese word", prompt)

        # Duplicate sentence removed from GENERAL_MODE_GUIDANCE
        self.assertNotIn("豆包 stays 豆包", GENERAL_MODE_GUIDANCE)
        self.assertIn("豆包", DICTATION_GOAL_AND_RULES)

        # 3. No auto inline backticks (unless speaker explicitly dictated backticks)
        self.assertIn("inline backticks", REFINER_HEADER)
        self.assertIn("/compact", REFINER_HEADER)
        self.assertIn("unless the speaker explicitly dictated backticks", REFINER_HEADER)
        self.assertIn("unless the speaker explicitly dictated backticks", SINGLE_HOP_HEADER)
        self.assertIn("inline backticks (unless explicitly dictated)", REFINER_TASK_REMINDER)

        # 4. AGY multi-turn reminder clarifies current latest draft only (in-place)
        self.assertIn("current latest <asr_draft_to_clean>", REFINER_TASK_REMINDER)
        self.assertIn("ignoring any earlier turns' drafts or output formats", REFINER_TASK_REMINDER)

        # 5. Single-hop Zero deliberation parity
        self.assertIn("Zero deliberation:", SINGLE_HOP_OUTPUT_LINE)
        self.assertIn("Zero deliberation:", SINGLE_HOP_SYSTEM_PROMPT)
        self.assertIn("Zero deliberation:", SINGLE_HOP_GENERAL_SYSTEM_PROMPT)
        self.assertIn("Zero deliberation:", SINGLE_HOP_TASK_REMINDER)
        self.assertIn("unless explicitly dictated", SINGLE_HOP_TASK_REMINDER)


class TestBundle4NoopFallbackAndProtocolEcho(unittest.TestCase):
    def test_4_2_noop_and_fallback_preserve_asr_draft_tags(self) -> None:
        raw = "<asr_draft_to_clean>保留原始标签【】不要删</asr_draft_to_clean>"
        noop = NoopRefiner()
        res_str = noop.refine(raw)
        self.assertEqual(res_str.text, "<asr_draft_to_clean>保留原始标签不要删</asr_draft_to_clean>")
        self.assertEqual(res_str.used_fallback, "")

        asr_sh = AsrResult(
            text=raw,
            provider="gemini",
            model="gemini-3.5-flash",
            latency_ms=42,
            is_single_hop_refined=True,
            input_tokens=10,
            output_tokens=5,
        )
        res_sh = noop.refine(asr_sh)
        self.assertEqual(res_sh.text, "<asr_draft_to_clean>保留原始标签不要删</asr_draft_to_clean>")
        self.assertEqual(res_sh.used_fallback, "single_hop_passthrough")
        self.assertEqual(res_sh.input_tokens, 10)

        fb = _fallback_result(raw, "openai", "gpt-6-luna", 0.0, lambda: 0.01, "asr_draft", "boom")
        self.assertEqual(fb.text, "<asr_draft_to_clean>保留原始标签不要删</asr_draft_to_clean>")
        self.assertEqual(fb.used_fallback, "asr_draft")

    def test_4_2_protocol_echo_helper_boundaries(self) -> None:
        self.assertFalse(_is_protocol_block_echo("", "hello"))
        self.assertFalse(_is_protocol_block_echo("   ", "hello"))
        self.assertFalse(_is_protocol_block_echo("正常的精修文本", "正常的精修文本"))

        # Echoed <task_reminder> when draft does not contain it -> True
        self.assertTrue(_is_protocol_block_echo(REFINER_TASK_REMINDER, "帮我看看报错"))
        self.assertTrue(_is_protocol_block_echo("正文\n</task_reminder>", "帮我看看报错"))
        self.assertTrue(_is_protocol_block_echo("<task_reminder>custom echoed text</task_reminder>", "普通文本"))
        # Official reminder signature sentences caught even when draft mentions <task_reminder> literally
        self.assertTrue(_is_protocol_block_echo(REFINER_TASK_REMINDER, "检查一下 <task_reminder> 的措辞"))
        self.assertTrue(
            _is_protocol_block_echo(
                "Zero deliberation: do NOT spend internal reasoning analyzing rules",
                "讨论 <task_reminder> 的写法",
            )
        )
        # Single inline mention of <task_reminder> in normal discussion is NOT false-positived (even if draft lacked <>)
        self.assertFalse(_is_protocol_block_echo("检查一下 <task_reminder> 的措辞", "检查一下 <task_reminder> 的措辞"))
        self.assertFalse(_is_protocol_block_echo("帮我看看 <task_reminder> 标签怎么写", "帮我看看 task_reminder 标签怎么写"))

        # Protocol reference headers -> True unless draft already contains them
        self.assertTrue(
            _is_protocol_block_echo(
                "[READ-ONLY BACKGROUND LOG — Transcript between the speaker and a separate downstream CLI agent.]",
                "打开日志",
            )
        )
        self.assertTrue(
            _is_protocol_block_echo(
                "[READ-ONLY PRIOR SESSION REFERENCE — Excerpt from an earlier conversation]",
                "看看之前会话",
            )
        )
        self.assertFalse(
            _is_protocol_block_echo(
                "日志头是 [READ-ONLY BACKGROUND LOG",
                "日志头是 [READ-ONLY BACKGROUND LOG",
            )
        )

        # Protocol read_only open tag checked per tag name: draft containing one tag never exempts a different tag
        self.assertTrue(
            _is_protocol_block_echo(
                '<session_reference_log read_only="true">\n[User] hi\n</session_reference_log>',
                "继续修复",
            )
        )
        self.assertTrue(
            _is_protocol_block_echo(
                '<session_reference_log read_only="true">ok</session_reference_log>\n'
                '<workspace_git_status read_only="true">M refiner.py</workspace_git_status>',
                '核对 <session_reference_log read_only="true"> 结构',
            )
        )
        self.assertFalse(
            _is_protocol_block_echo(
                '核对 <session_reference_log read_only="true"> 结构',
                '核对 <session_reference_log read_only="true"> 结构',
            )
        )
        self.assertTrue(
            _is_protocol_block_echo(
                "<workspace_git_status>\nM refiner.py\n</workspace_git_status>",
                "看下状态",
            )
        )
        self.assertFalse(
            _is_protocol_block_echo(
                "我们用了 <session_reference_log> 包装日志",
                "我们用了 <session_reference_log> 包装日志",
            )
        )

    def test_4_2_all_four_refiners_fallback_on_protocol_echo_without_retry(self) -> None:
        # 1. OpenAICompatibleRefiner
        oai_calls = 0

        def _oai_echo_tx(_req: HttpRequest) -> HttpResponse:
            nonlocal oai_calls
            oai_calls += 1
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": REFINER_TASK_REMINDER}}]}).encode("utf-8"),
            )

        cfg_oai = Config(
            refiner=RefinerConfig(
                provider="openai-compatible",
                base_url="http://127.0.0.1:8080/v1",
                model="local-m",
                max_retries=2,
            )
        )
        res_oai = OpenAICompatibleRefiner(cfg_oai, env={}, transport=_oai_echo_tx).refine("原稿一")
        self.assertEqual((res_oai.text, res_oai.used_fallback, res_oai.retries, oai_calls), ("原稿一", "asr_draft", 0, 1))
        self.assertEqual(res_oai.warning, "refiner echoed protocol block")

        # 2. GeminiRefiner
        gem_calls = 0

        def _gem_echo_tx(_req: HttpRequest) -> HttpResponse:
            nonlocal gem_calls
            gem_calls += 1
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": "[READ-ONLY PRIOR SESSION REFERENCE — Excerpt from earlier]"
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ).encode("utf-8"),
            )

        gem_env = {"GEMINI_API_KEY": "AIza-echo-" + ("a" * 16)}
        cfg_gem = Config(refiner=RefinerConfig(provider="gemini", max_retries=2))
        res_gem = GeminiRefiner(
            cfg_gem, resolve_credentials(cfg_gem, gem_env), env=gem_env, transport=_gem_echo_tx
        ).refine("原稿二")
        self.assertEqual((res_gem.text, res_gem.used_fallback, res_gem.retries, gem_calls), ("原稿二", "asr_draft", 0, 1))
        self.assertEqual(res_gem.warning, "refiner echoed protocol block")

        # 3. OpenAIResponsesRefiner
        resp_calls = 0

        def _resp_echo_tx(_req: HttpRequest) -> HttpResponse:
            nonlocal resp_calls
            resp_calls += 1
            sse = (
                'data: {"type":"response.output_text.delta","delta":"<task_reminder>echo</task_reminder>"}\n\n'
                'data: {"type":"response.completed","response":{"status":"completed","output":[]}}\n\n'
            )
            return HttpResponse(200, {"content-type": "text/event-stream"}, sse.encode("utf-8"))

        resp_env = {"OPENAI_API_KEY": "sk-resp-echo-" + ("b" * 16)}
        cfg_resp = Config(refiner=RefinerConfig(provider="openai", max_retries=2))
        ref_resp = OpenAIResponsesRefiner(
            cfg_resp, resolve_credentials(cfg_resp, resp_env), env=resp_env, transport=_resp_echo_tx
        )
        try:
            res_resp = ref_resp.refine("原稿三")
        finally:
            ref_resp.close()
        self.assertEqual(
            (res_resp.text, res_resp.used_fallback, res_resp.retries, resp_calls),
            ("原稿三", "asr_draft", 0, 1),
        )
        self.assertEqual(res_resp.warning, "refiner echoed protocol block")

        # 4. AgyRefiner: Turn 1 succeeds -> Turn 2 protocol echo blocked & dirty state NOT committed -> Turn 3 rebuilds fresh session
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_bin = tmp / ("agy.exe" if os.name == "nt" else "agy")
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            cfg_agy = Config(refiner=RefinerConfig(provider="agy", max_retries=2))
            agy_ref = AgyRefiner(cfg_agy, env={"AGY_BIN": str(fake_bin), "HOME": str(tmp)}, runtime_dir=tmp)
            try:
                acp_seen: list[tuple[str, str]] = []
                acp_outputs = iter(
                    [
                        ("干净输出一", "cid-clean-1", "gemini-3.5-flash", (100, 0, 10, 0), 5),
                        (REFINER_TASK_REMINDER, "cid-dirty-2", "gemini-3.5-flash", (120, 80, 30, 0), 2),
                        ("重建后干净输出三", "cid-rebuilt-3", "gemini-3.5-flash", (110, 0, 12, 0), 4),
                    ]
                )

                def _fake_acp(**kw: object) -> tuple[str, str, str, tuple[int | None, ...], int]:
                    acp_seen.append((str(kw.get("conversation_id") or ""), str(kw.get("prompt_text") or "")))
                    return next(acp_outputs)

                agy_ref._run_acp_session = _fake_acp  # type: ignore[method-assign]
                r1 = agy_ref.refine("第一句", session_key="sess-agy-echo", mode="agent")
                self.assertEqual((r1.text, r1.used_fallback), ("干净输出一", ""))
                st = agy_ref._get_thread_state(("sess-agy-echo", "agent"))
                self.assertEqual(st.conversation_id, "cid-clean-1")
                self.assertEqual(st.turn_count, 1)

                r2 = agy_ref.refine("第二句正常口述", session_key="sess-agy-echo", mode="agent")
                self.assertEqual((r2.text, r2.used_fallback), ("第二句正常口述", "asr_draft"))
                self.assertEqual(r2.warning, "refiner echoed protocol block")
                # Dirty thread state MUST NOT be committed after protocol echo!
                self.assertEqual(st.conversation_id, "")
                self.assertEqual(st.turn_count, 0)
                self.assertEqual(st.sent_blocks, ())

                # Turn 3 rebuilds a brand-new ACP session (conversation_id="" + full system prompt)
                r3 = agy_ref.refine("第三句重建会话", session_key="sess-agy-echo", mode="agent")
                self.assertEqual((r3.text, r3.used_fallback), ("重建后干净输出三", ""))
                self.assertEqual([cid for cid, _ in acp_seen], ["", "cid-clean-1", ""])
                self.assertIn("You have no tools available.", acp_seen[2][1])
                self.assertEqual(st.conversation_id, "cid-rebuilt-3")
                self.assertEqual(st.turn_count, 1)
            finally:
                agy_ref.close()


class TestBundle4ReservedTagNeutralization(unittest.TestCase):
    def test_4_3_minimal_idempotent_escape_and_agy_slice_compatibility(self) -> None:
        sample = (
            "a & b &lt;task_reminder>\n"
            "<vocabulary_hints>foo</vocabulary_hints>\n"
            '<prior_session_reference read_only="true">p</prior_session_reference>\n'
            '<session_reference_log chunk="1">l</session_reference_log>\n'
            "<workspace_git_status/>g</WORKSPACE_GIT_STATUS>\n"
            "<asr_draft_to_clean>d</asr_draft_to_clean>\n"
            "<TASK_REMINDER>r</task_reminder>\n"
            "<session_context>\n"
            "<session_context_extra>keep</session_context_extra>\n"
            "<task_reminder_v2>keep</task_reminder_v2>\n"
            '<div class="task_reminder">keep</div>\n'
            "truncated <task_reminder"
        )
        escaped = _neutralize_reserved_boundary_tags(sample)
        # Idempotent
        self.assertEqual(_neutralize_reserved_boundary_tags(escaped), escaped)
        # Never escapes '&'
        self.assertIn("a & b &lt;task_reminder>", escaped)
        self.assertNotIn("&amp;", escaped)
        # All 6+1 reserved tags neutralized (open, close, attrs, self-closing, uppercase, EOL truncated)
        for expected in (
            "&lt;vocabulary_hints>foo&lt;/vocabulary_hints>",
            '&lt;prior_session_reference read_only="true">p&lt;/prior_session_reference>',
            '&lt;session_reference_log chunk="1">l&lt;/session_reference_log>',
            "&lt;workspace_git_status/>g&lt;/WORKSPACE_GIT_STATUS>",
            "&lt;asr_draft_to_clean>d&lt;/asr_draft_to_clean>",
            "&lt;TASK_REMINDER>r&lt;/task_reminder>",
            "&lt;session_context>",
            "truncated &lt;task_reminder",
        ):
            self.assertIn(expected, escaped)
        # Same-prefix non-reserved tags and normal HTML stay untouched
        self.assertIn("<session_context_extra>keep</session_context_extra>", escaped)
        self.assertIn("<task_reminder_v2>keep</task_reminder_v2>", escaped)
        self.assertIn('<div class="task_reminder">keep</div>', escaped)

        # Windows CRLF line endings with EOL-truncated reserved tags
        crlf_sample = "truncated <task_reminder\r\nnext line\r\n</asr_draft_to_clean>\r\n"
        crlf_escaped = _neutralize_reserved_boundary_tags(crlf_sample)
        self.assertEqual(crlf_escaped, "truncated &lt;task_reminder\r\nnext line\r\n&lt;/asr_draft_to_clean>\r\n")
        self.assertEqual(_neutralize_reserved_boundary_tags(crlf_escaped), crlf_escaped)

        # Applied in all three format_* helpers
        prior_blk = format_prior_session_reference_chunk("old <task_reminder>x</task_reminder>")
        self.assertIn("&lt;task_reminder>x&lt;/task_reminder>", prior_blk)
        self.assertTrue(prior_blk.startswith('<prior_session_reference read_only="true"'))
        self.assertTrue(prior_blk.endswith("</prior_session_reference>"))

        git_blk = format_workspace_git_block("M file_with_<asr_draft_to_clean>.py & ok")
        self.assertIn("M file_with_&lt;asr_draft_to_clean>.py & ok", git_blk)
        self.assertTrue(git_blk.startswith('<workspace_git_status read_only="true">'))
        self.assertTrue(git_blk.endswith("</workspace_git_status>"))

        # build_final_refiner_block NEVER escapes draft_text itself, while still escaping git_context
        final_blk = build_final_refiner_block(
            "请检查 <task_reminder> 和 <asr_draft_to_clean> & 符号",
            git_context="M <task_reminder>.txt",
        )
        self.assertIn("M &lt;task_reminder>.txt", final_blk)
        self.assertIn("<asr_draft_to_clean>\n请检查 <task_reminder> 和 <asr_draft_to_clean> & 符号\n</asr_draft_to_clean>", final_blk)

        # AGY append-only slice delta remains prefix-monotonic and free of double-escaping
        turn1 = format_session_reference_chunk("[User]\n讨论 <task_reminder> 与 <session_context>")
        turn2 = format_session_reference_chunk(
            "[User]\n讨论 <task_reminder> 与 <session_context>\n[Assistant]\n修复 </asr_draft_to_clean> & done"
        )
        can_resume, delta = _compute_agy_context_delta((turn1,), [turn2])
        self.assertTrue(can_resume)
        self.assertEqual(len(delta), 1)
        self.assertIn("&lt;/asr_draft_to_clean> & done", delta[0])
        self.assertNotIn("&amp;lt;", delta[0])


class TestBundle4AffinityKeysAndProtocolDetails(unittest.TestCase):
    def test_4_4_official_whitelist_affinity_keys(self) -> None:
        def _run_chat(
            provider: str,
            *,
            base_url: str = "",
            model: str = "",
            session_key: str = "codex:sess-secret-path",
            workspace_cwd: str = "/Users/secret/project",
            env: dict[str, str] | None = None,
        ) -> tuple[OpenAICompatibleRefiner, dict[str, object]]:
            reqs: list[HttpRequest] = []

            def _tx(req: HttpRequest) -> HttpResponse:
                reqs.append(req)
                return HttpResponse(
                    200,
                    {"content-type": "application/json"},
                    json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8"),
                )

            cfg = Config(refiner=RefinerConfig(provider=provider, base_url=base_url, model=model))
            eff_env = env if env is not None else {}
            ref = OpenAICompatibleRefiner(
                cfg, resolve_credentials(cfg, eff_env), provider_name=provider, env=eff_env, transport=_tx
            )
            ref.refine("测试亲和键", session_key=session_key, workspace_cwd=workspace_cwd)
            return ref, json.loads(reqs[-1].body.decode("utf-8"))

        # 1. OpenRouter official -> session_id (privacy-safe UUID, no raw session_key/cwd)
        or_env = {"OPENROUTER_API_KEY": "sk-or-v1-" + ("a" * 20)}
        ref_or, body_or = _run_chat("openrouter", env=or_env)
        self.assertIn("session_id", body_or)
        self.assertNotIn("prompt_cache_key", body_or)
        sid = str(body_or["session_id"])
        uuid.UUID(sid)  # valid UUID
        self.assertNotIn("sess-secret-path", sid)
        self.assertNotIn("project", sid)

        # Same instance + empty session_key/cwd reuses stable instance-level _default_session_uuid
        reqs_empty: list[HttpRequest] = []
        ref_or.transport = lambda req: (
            reqs_empty.append(req)
            or HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8"),
            )
        )
        ref_or.refine("无会话1", session_key="", workspace_cwd="")
        ref_or.refine("无会话2", session_key="", workspace_cwd="")
        sid_e1 = json.loads(reqs_empty[0].body.decode("utf-8"))["session_id"]
        sid_e2 = json.loads(reqs_empty[1].body.decode("utf-8"))["session_id"]
        self.assertEqual(sid_e1, sid_e2)
        self.assertEqual(sid_e1, ref_or._default_session_uuid)

        # 2. OpenRouter custom proxy -> NO session_id / prompt_cache_key
        _, body_or_proxy = _run_chat("openrouter", base_url="https://proxy.example.com/v1", env=or_env)
        self.assertNotIn("session_id", body_or_proxy)
        self.assertNotIn("prompt_cache_key", body_or_proxy)

        # 3. Official OpenAI Chat Completions (/v1/chat/completions) -> NO prompt_cache_key / session_id
        #    (prompt_cache_key is strictly limited to official https://api.openai.com/v1/responses)
        oai_env = {"OPENAI_API_KEY": "sk-oai-" + ("b" * 20)}
        _, body_oai = _run_chat(
            "openai",
            base_url="https://api.openai.com/v1/chat/completions",
            model="gpt-4o-mini",
            env=oai_env,
        )
        self.assertNotIn("prompt_cache_key", body_oai)
        self.assertNotIn("session_id", body_oai)

        # 4. OpenAI custom proxy -> NO prompt_cache_key / session_id
        _, body_oai_proxy = _run_chat(
            "openai",
            base_url="https://my-gateway.example.com/v1",
            model="gpt-4o-mini",
            env=oai_env,
        )
        self.assertNotIn("prompt_cache_key", body_oai_proxy)
        self.assertNotIn("session_id", body_oai_proxy)

        # 5. Volcengine, DeepSeek, DashScope, generic openai-compatible -> NO affinity keys injected
        volc_env = {"ARK_API_KEY": "ark-" + ("c" * 20)}
        _, body_volc = _run_chat("volcengine", model="doubao-seed-2-0-lite", env=volc_env)
        self.assertNotIn("prompt_cache_key", body_volc)
        self.assertNotIn("session_id", body_volc)

        ds_env = {"DEEPSEEK_API_KEY": "sk-ds-" + ("d" * 20)}
        _, body_ds = _run_chat("deepseek", env=ds_env)
        self.assertNotIn("prompt_cache_key", body_ds)
        self.assertNotIn("session_id", body_ds)

        _, body_compat = _run_chat(
            "openai-compatible",
            base_url="http://127.0.0.1:8080/v1",
            model="local-qwen",
            env={},
        )
        self.assertNotIn("prompt_cache_key", body_compat)
        self.assertNotIn("session_id", body_compat)

    def test_4_5_gemini_plan_a_no_tools_unified_anthropic_breakpoints_and_agy_general_guard(self) -> None:
        # 1. Gemini Plan A: single user turn with ordered parts, zero synthetic model/Understood.
        self.assertEqual(
            _build_gemini_contents([], "FINAL"),
            [{"role": "user", "parts": [{"text": "FINAL"}]}],
        )
        c_multi = _build_gemini_contents(["VOCAB", "LOG0", "LOG1"], "FINAL")
        self.assertEqual(
            c_multi,
            [
                {
                    "role": "user",
                    "parts": [{"text": "VOCAB"}, {"text": "LOG0"}, {"text": "LOG1"}, {"text": "FINAL"}],
                }
            ],
        )

        # 2. Unified CODEX_NO_TOOLS_NOTE in resolve_refiner_prompt after extra_instructions (idempotent)
        p_agent = resolve_refiner_prompt(None, mode="agent")
        self.assertTrue(p_agent.endswith(CODEX_NO_TOOLS_NOTE))
        cfg_extra = Config(refiner=RefinerConfig(extra_instructions=("Rule A",)))
        p_extra = resolve_refiner_prompt(cfg_extra, mode="agent")
        self.assertIn(CODEX_NO_TOOLS_NOTE, p_extra)
        self.assertLess(p_extra.index("- Rule A"), p_extra.index("You have no tools available."))
        self.assertTrue(
            resolve_refiner_prompt(cfg_extra, mode="agent", inline_hotwords_enabled=False).endswith(
                CODEX_NO_TOOLS_NOTE
            )
        )

        cfg_already = Config(refiner=RefinerConfig(extra_instructions=("Remember: No Tools Available here.",)))
        p_already = resolve_refiner_prompt(cfg_already, mode="agent")
        self.assertEqual(p_already.lower().count("no tools available"), 1)
        self.assertNotIn(CODEX_NO_TOOLS_NOTE, p_already)

        # 3. Anthropic breakpoints: [vocab, log0] -> (0, 1); [log0] -> (0,) with no negative index bug
        a_model = "anthropic/claude-sonnet-5"
        vocab = '<vocabulary_hints read_only="true">\nAlpha\n</vocabulary_hints>'
        log0 = '<session_reference_log read_only="true">\nL0\n</session_reference_log>'
        log1 = '<session_reference_log read_only="true">\nL1\n</session_reference_log>'
        self.assertEqual(openrouter_cache_breakpoints("openrouter", a_model, context_blocks=(vocab, log0)), (0, 1))
        self.assertEqual(openrouter_cache_breakpoints("openrouter", a_model, context_blocks=(log0,)), (0,))
        self.assertEqual(openrouter_cache_breakpoints("openrouter", a_model, 1), (0,))
        self.assertEqual(openrouter_cache_breakpoints("openrouter", a_model, context_blocks=(vocab,)), (0,))
        self.assertEqual(openrouter_cache_breakpoints("openrouter", a_model, context_blocks=(vocab, log0, log1)), (1, 2))
        self.assertEqual(openrouter_cache_breakpoints("openrouter", a_model, context_blocks=("   ",)), ())

        # 4. AgyRefiner general mode hard guard: never creates/reuses thread_state even if session_key passed
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_bin = tmp / ("agy.exe" if os.name == "nt" else "agy")
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            cfg_agy = Config(refiner=RefinerConfig(provider="agy"))
            agy_ref = AgyRefiner(cfg_agy, env={"AGY_BIN": str(fake_bin), "HOME": str(tmp)}, runtime_dir=tmp)
            try:
                seen_cids: list[str] = []
                seen_track: list[bool] = []

                def _fake_acp(**kw: object) -> tuple[str, str, str, tuple[int | None, ...], int]:
                    seen_cids.append(str(kw.get("conversation_id") or ""))
                    seen_track.append(bool(kw.get("track_loaded_session")))
                    return "普通聊天结果", f"cid-{len(seen_cids)}", "gemini-3.5-flash", (50, 0, 10, 0), 1

                agy_ref._run_acp_session = _fake_acp  # type: ignore[method-assign]
                r1 = agy_ref.refine("第一句聊天", session_key="codex:leaked-key", mode="general")
                r2 = agy_ref.refine("第二句聊天", session_key="codex:leaked-key", mode="general")
                self.assertEqual((r1.text, r2.text), ("普通聊天结果", "普通聊天结果"))
                self.assertEqual(seen_cids, ["", ""])
                self.assertEqual(seen_track, [False, False])
                self.assertEqual(agy_ref._threads, {})
            finally:
                agy_ref.close()


class TestBundle4ChatGptOAuthUrlSecurity(unittest.TestCase):
    def test_chatgpt_oauth_locks_to_official_https_api_openai_com(self) -> None:
        # Allowed exact official HTTPS api.openai.com/v1/responses targets
        self.assertTrue(_is_strict_official_openai_responses_url("https://api.openai.com/v1/responses"))
        self.assertTrue(_is_strict_official_openai_responses_url("https://api.openai.com:443/v1/responses"))

        # Disallowed non-official, HTTP downgrade, non-443 port, userinfo, path/query/fragment, or loopback
        bad_urls = (
            "http://api.openai.com/v1/responses",
            "https://chatgpt.com/backend-api/codex/responses",
            "https://evil.example.com/v1/responses",
            "https://api.openai.com.evil.com/v1/responses",
            "https://sub.api.openai.com/v1/responses",
            "https://api.openai.com:8443/v1/responses",
            "https://user:pass@api.openai.com/v1/responses",
            "https://@api.openai.com/v1/responses",
            "https://:@api.openai.com/v1/responses",
            "https://api.openai.com/v1/chat/completions",
            "https://api.openai.com/v1/responses?leak=1",
            "https://api.openai.com/v1/responses#frag",
            "http://127.0.0.1:11434/v1/responses",
            "https://api.openai.com:badport/v1/responses",
        )
        for bad in bad_urls:
            with self.subTest(bad=bad):
                self.assertFalse(_is_strict_official_openai_responses_url(bad))

        # All chatgpt.com/backend-api/* routes are unconditionally forbidden
        for forbidden_url in (
            "https://chatgpt.com/backend-api/codex",
            "https://chatgpt.com/backend-api/codex/responses",
            "https://chatgpt.com/backend-api/transcribe",
            "https://sub.chatgpt.com/backend-api/codex/responses",
        ):
            self.assertTrue(is_forbidden_chatgpt_backend_api_url(forbidden_url))
            self.assertTrue(_is_forbidden_chatgpt_backend_api_url(forbidden_url))

        # End-to-end OpenAIResponsesRefiner in chatgpt OAuth mode: custom base_url or api_key_env blocks BEFORE transport (0 calls)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            app_home = home / ".agent-voice-input"
            _write_chatgpt_oauth_store(app_home)
            sent_reqs: list[HttpRequest] = []

            def _should_not_be_called(req: HttpRequest) -> HttpResponse:
                sent_reqs.append(req)
                raise AssertionError("OAuth token leaked to custom base_url!")

            cfg_bad = Config(
                refiner=RefinerConfig(
                    provider="chatgpt",
                    base_url="https://custom-proxy.example.com/v1",
                )
            )
            with self.assertRaises(ConfigError) as cm_bad:
                OpenAIResponsesRefiner(
                    cfg_bad,
                    provider_name="chatgpt",
                    env={"HOME": str(home)},
                    transport=_should_not_be_called,
                )
            self.assertIn("https://api.openai.com/v1", str(cm_bad.exception))
            self.assertEqual(sent_reqs, [])

            # _probe_stage_ping (both custom transport & default TLS probe) rejects custom base_url with 0 I/O
            ping_env = {"HOME": str(home)}
            ping_creds = resolve_credentials(cfg_bad, ping_env)
            st_tx, _, msg_tx = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg_bad,
                creds=ping_creds,
                env=ping_env,
                base_url=cfg_bad.refiner.base_url,
                transport=_should_not_be_called,
                cache={},
            )
            self.assertEqual(st_tx, "FAIL")
            self.assertEqual(sent_reqs, [])
            self.assertIn("https://api.openai.com/v1", msg_tx)

            with mock.patch.object(
                _InstanceKeepAlivePool,
                "acquire",
                side_effect=AssertionError("TLS socket connect must not happen on non-official base_url"),
            ):
                st_tls, _, msg_tls = cli_ping_mod._probe_stage_ping(
                    stage="refiner",
                    provider="chatgpt",
                    cfg=cfg_bad,
                    creds=ping_creds,
                    env=ping_env,
                    base_url=cfg_bad.refiner.base_url,
                    transport=None,
                    cache={},
                    allow_inference=True,
                )
            self.assertEqual(st_tls, "FAIL")
            self.assertIn("https://api.openai.com/v1", msg_tls)

            # Valid chatgpt OAuth (empty base_url) resolves strictly to official https://api.openai.com/v1/responses
            cfg_ok = Config(refiner=RefinerConfig(provider="chatgpt"))
            ref_ok = OpenAIResponsesRefiner(cfg_ok, provider_name="chatgpt", env={"HOME": str(home)})
            try:
                target = ref_ok._resolve_endpoint_and_auth()
                self.assertEqual(target.url, "https://api.openai.com/v1/responses")
                self.assertTrue(target.is_chatgpt_oauth)
            finally:
                ref_ok.close()

        # openai API-key mode allows custom gateways and never leaks prompt_cache_key or session-id there
        ak_reqs: list[HttpRequest] = []

        def _ak_tx(req: HttpRequest) -> HttpResponse:
            ak_reqs.append(req)
            sse = (
                'data: {"type":"response.output_text.delta","delta":"API网关精修成功"}\n\n'
                'data: {"type":"response.completed","response":{"status":"completed","output":[]}}\n\n'
            )
            return HttpResponse(200, {"content-type": "text/event-stream"}, sse.encode("utf-8"))

        env_ak = {"OPENAI_API_KEY": "sk-custom-gw-12345"}
        cfg_ak = Config(
            refiner=RefinerConfig(
                provider="openai",
                api="responses",
                base_url="https://my-api-gateway.example.com/v1",
            )
        )
        ref_ak = OpenAIResponsesRefiner(
            cfg_ak, resolve_credentials(cfg_ak, env_ak), provider_name="openai", env=env_ak, transport=_ak_tx
        )
        try:
            res_ak = ref_ak.refine("兼容网关草稿", session_key="sess-custom-gw")
        finally:
            ref_ak.close()
        self.assertEqual(res_ak.text, "API网关精修成功")
        self.assertEqual(res_ak.used_fallback, "")
        self.assertEqual(len(ak_reqs), 1)
        self.assertEqual(ak_reqs[0].url, "https://my-api-gateway.example.com/v1/responses")
        ak_body = json.loads(ak_reqs[0].body.decode("utf-8"))
        self.assertNotIn("prompt_cache_key", ak_body)
        self.assertNotIn("session-id", {k.lower() for k in ak_reqs[0].headers})


if __name__ == "__main__":
    unittest.main()
