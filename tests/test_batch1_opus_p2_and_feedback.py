"""Targeted unit tests for Batch 1: startup HUD delay, Opus P2-1/P2-2, and Ubuntu feedback items."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input import cli as cli_mod  # noqa: E402
from agent_voice_input import cli_run as cli_run_mod  # noqa: E402
from agent_voice_input import cli_setup as cli_setup_mod  # noqa: E402
from agent_voice_input import cli_doctor as cli_doctor_mod  # noqa: E402
from agent_voice_input import cli_ping as cli_ping_mod  # noqa: E402
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.audio_proc import AudioGateResult, pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.cancel import CancelToken  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    CODEX_PUBLIC_FALLBACK_MODELS,
    Config,
    HotkeyConfig,
    RefinerConfig,
    _is_codex_lightweight_model_slug,
    read_codex_models_cache,
    resolve_codex_default_model,
    resolve_credentials,
)
from agent_voice_input.daemon import VoiceInputDaemon  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    PipelineResult,
    build_pipeline_summary,
    sanitize_model_display,
)
from agent_voice_input.http_retry import classify_http_error_category  # noqa: E402
from agent_voice_input.http_transport import (  # noqa: E402
    HttpRequest,
    HttpResponse,
)
from agent_voice_input.hud import format_refiner_fallback_hud_text  # noqa: E402
from agent_voice_input.linux_env import LinuxSession  # noqa: E402
from agent_voice_input.linux_hotkeys import describe_linux_hotkey_status  # noqa: E402
from agent_voice_input.linux_hotkeys_gnome import get_gnome_hotkey_status  # noqa: E402
from agent_voice_input.platform_common import ForegroundWindow, JsonlShimMixin, PasteOutcome  # noqa: E402
from agent_voice_input.platform_linux import LinuxPlatform  # noqa: E402
from agent_voice_input.refiner import probe_api_key_refiner_inference  # noqa: E402
from agent_voice_input.refiner_core import (  # noqa: E402
    BaseRefiner,
    RefinerResult,
    _RefinerAttemptError,
    _is_codex_model_unsupported_error,
    _is_codex_model_unsupported_text,
)
from agent_voice_input.refiner_responses import CodexRefiner, OpenAIResponsesRefiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402


def _voiced_wav() -> bytes:
    samples = [int(12000 * ((i % 40) - 20) / 20) for i in range(16000)]
    return pack_pcm16_mono_wav(samples)


def _sse_ok_bytes(text: str) -> bytes:
    payload = {
        "type": "response.completed",
        "response": {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": text}],
                }
            ],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


class _FakeStdout:
    def __init__(self, proc: _FakeColdStartProc) -> None:
        self._proc = proc
        self._sent_ready = False

    def readline(self) -> str:
        if not self._sent_ready:
            self._proc._ready_gate.wait(timeout=3.0)
            self._sent_ready = True
            if self._proc._killed or not self._proc._emit_ready:
                return ""
            return json.dumps({"event": "ready", "ok": True, "caps": ["rec"]}) + "\n"
        while not self._proc._killed:
            time.sleep(0.01)
        return ""

    def close(self) -> None:
        pass


class _FakeColdStartProc:
    def __init__(self, *, ready_gate: threading.Event, emit_ready: bool = True) -> None:
        self._ready_gate = ready_gate
        self._emit_ready = emit_ready
        self._killed = False
        self.kill_calls = 0
        self.stdin = io.StringIO()
        self.stderr = io.StringIO()
        self.stdout = _FakeStdout(self)

    def poll(self) -> int | None:
        return -9 if self._killed else None

    def kill(self) -> None:
        self.kill_calls += 1
        self._killed = True
        self._ready_gate.set()

    def terminate(self) -> None:
        self.kill()

    def wait(self, timeout: float | None = None) -> int:
        _ = timeout
        return -9 if self._killed else 0


class Batch1OpusP2AndFeedbackTests(unittest.TestCase):
    def test_startup_hud_delay_raised_to_1_2s(self) -> None:
        self.assertEqual(VoiceInputDaemon._STARTUP_HUD_DELAY_SEC, 1.2)

    def test_opus_p2_1_ensure_shim_cancel_during_cold_start_preserves_healthy_shim(self) -> None:
        """Opus P2-1: cancelling _ensure_shim(cancel_token=...) must not kill a healthy cold-starting shim."""
        ready_gate = threading.Event()
        spawned_evt = threading.Event()
        procs: list[_FakeColdStartProc] = []

        class _TestBridge(JsonlShimMixin):
            _shim_graceful = False
            _shim_label = "wsl_cold_start_test"
            _shim_ready_timeout = 2.0

            def __init__(self) -> None:
                self.cfg = Config()
                self.env = {}
                self._init_shim_bridge()

            def _build_shim_cmd(self, *, stop_evt: object = None) -> list[str] | None:
                return ["fake-shim"]

        bridge = _TestBridge()

        def _fake_popen(*_args: object, **_kwargs: object) -> _FakeColdStartProc:
            p = _FakeColdStartProc(ready_gate=ready_gate, emit_ready=True)
            procs.append(p)
            spawned_evt.set()
            return p

        try:
            with mock.patch("agent_voice_input.platform_common.subprocess.Popen", side_effect=_fake_popen):
                tok = CancelToken()
                result_box: list[bool] = []

                def _caller() -> None:
                    result_box.append(bridge._ensure_shim(cancel_token=tok))

                th = threading.Thread(target=_caller, daemon=True)
                th.start()
                self.assertTrue(spawned_evt.wait(timeout=2.0), "background spawn should start Popen")
                # Cancel the recording caller while the cold-starting shim has not emitted ready yet
                self.assertTrue(tok.cancel("cancelled"))
                th.join(timeout=1.0)
                self.assertFalse(th.is_alive())
                self.assertEqual(result_box, [False])
                self.assertEqual(len(procs), 1)
                self.assertEqual(procs[0].kill_calls, 0, "cancelling one caller must not kill spawning shim")

                # Let the background cold-start finish ready; shim must stay alive and healthy
                ready_gate.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not bridge.is_shim_ok():
                    time.sleep(0.01)
                self.assertTrue(bridge.is_shim_ok(), "background spawn must finish promoting healthy shim")
                self.assertEqual(procs[0].kill_calls, 0)
                self.assertTrue(bridge._ensure_shim(cancel_token=CancelToken()))
        finally:
            ready_gate.set()
            bridge.close()

    def test_opus_p2_1_ensure_shim_cancel_still_schedules_respawn_if_bg_spawn_fails(self) -> None:
        """Opus P2-1: when caller cancels and bg spawn later fails, respawn scheduling must still run."""
        ready_gate = threading.Event()
        spawned_evt = threading.Event()
        respawn_called = threading.Event()

        class _FailingBridge(JsonlShimMixin):
            _shim_graceful = False
            _shim_label = "wsl_cold_fail_test"
            _shim_ready_timeout = 0.25

            def __init__(self) -> None:
                self.cfg = Config()
                self.env = {}
                self._init_shim_bridge()

            def _build_shim_cmd(self, *, stop_evt: object = None) -> list[str] | None:
                return ["fake-shim"]

            def _schedule_respawn_if_needed(self) -> None:
                respawn_called.set()

        bridge = _FailingBridge()

        def _fake_popen(*_args: object, **_kwargs: object) -> _FakeColdStartProc:
            spawned_evt.set()
            return _FakeColdStartProc(ready_gate=ready_gate, emit_ready=False)

        try:
            with mock.patch("agent_voice_input.platform_common.subprocess.Popen", side_effect=_fake_popen):
                tok = CancelToken()
                result_box: list[bool] = []
                th = threading.Thread(
                    target=lambda: result_box.append(bridge._ensure_shim(cancel_token=tok)),
                    daemon=True,
                )
                th.start()
                self.assertTrue(spawned_evt.wait(timeout=2.0))
                self.assertTrue(tok.cancel("cancelled"))
                th.join(timeout=1.0)
                self.assertEqual(result_box, [False])

                # Release the failing shim (EOF without ready) -> bg ensure fails & schedules respawn
                ready_gate.set()
                self.assertTrue(
                    respawn_called.wait(timeout=2.0),
                    "background spawn failure after caller cancel must still schedule respawn",
                )
        finally:
            ready_gate.set()
            bridge.close()

    def test_opus_p2_2_can_commit_skips_cancelled_stage1_predecessor(self) -> None:
        """Opus P2-2: targeted cancel of Stage 1 utterance A unblocks waiting utterance B immediately."""
        a_in_stage1 = threading.Event()
        release_a = threading.Event()
        b_pasted = threading.Event()
        pasted_texts: list[str] = []

        class _SlowAAsr(BaseAsrProvider):
            provider_name = "stub"

            def __init__(self) -> None:
                self._calls = 0
                self._lock = threading.Lock()

            def transcribe(
                self,
                wav_bytes: bytes,
                *,
                is_cancelled=None,
                cancel_token=None,
                **kwargs,
            ) -> AsrResult:
                _ = (wav_bytes, is_cancelled, cancel_token, kwargs)
                with self._lock:
                    self._calls += 1
                    idx = self._calls
                if idx == 1:
                    return AsrResult(text="utterance B", provider="stub", model="m1", latency_ms=5)
                a_in_stage1.set()
                release_a.wait(timeout=5.0)
                return AsrResult(text="utterance A", provider="stub", model="m1", latency_ms=5)

        class _EchoRefiner(BaseRefiner):
            provider_name = "stub"

            def refine(self, asr_input, **kwargs) -> RefinerResult:
                _ = kwargs
                txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                return RefinerResult(text=txt, provider="stub", model="r1", latency_ms=5)

        wav = _voiced_wav()

        class _StubPlatform:
            _shim_disabled = False
            last_shim_error = ""

            def is_shim_ok(self) -> bool:
                return True

            def start_event_listener(self, _cb, *, stop_evt: object = None) -> None:
                pass

            def start_recording(self, *_args, **_kwargs) -> None:
                pass

            def stop_recording(self, *_args, **_kwargs) -> tuple[bytes, str | None]:
                return wav, None

            def cancel_recording(self, *_args, **_kwargs) -> None:
                pass

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(process="Terminal", title="bash", hwnd=1)

            def deliver_text(self, text: str, **_kwargs) -> PasteOutcome:
                pasted_texts.append(text)
                if text == "utterance B":
                    b_pasted.set()
                return PasteOutcome(pasted=True, clipboard=True, reason="pasted")

            def hud(self, *_args, **_kwargs) -> None:
                pass

            def beep(self, *_args, **_kwargs) -> None:
                pass

            def close(self, *, deadline: float | None = None) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(parents=True)
            iso_env = {
                "HOME": str(root),
                "CODEX_HOME": str(root / "codex_home"),
                "AGENT_VOICE_INPUT_HOME": str(root / "avi_home"),
            }
            tracker = SessionTracker(home_dir=root, runtime_dir=rt, env=iso_env, proc_root=None)
            daemon = VoiceInputDaemon(
                Config(hotkey=HotkeyConfig(debounce_ms=0)),
                env=iso_env,
                runtime_dir=rt,
                platform=_StubPlatform(),
                asr_provider=_SlowAAsr(),
                refiner=_EchoRefiner(),
                tracker=tracker,
                paste_settle_sec=0.0,
            )
            try:
                win = ForegroundWindow(process="Terminal", title="bash", hwnd=1)
                orig_process_wav = __import__(
                    "agent_voice_input.daemon_pipeline", fromlist=["process_wav"]
                ).process_wav

                gate_calls = {"n": 0}
                gate_lock = threading.Lock()
                a_gate_entered = threading.Event()
                a_gate_release = threading.Event()

                def _controlled_process_wav(raw: bytes, *args, **kwargs):
                    with gate_lock:
                        gate_calls["n"] += 1
                        my_n = gate_calls["n"]
                    if my_n == 1:
                        a_gate_entered.set()
                        a_gate_release.wait(timeout=5.0)
                    return orig_process_wav(raw, *args, **kwargs)

                with mock.patch("agent_voice_input.daemon_pipeline.process_wav", side_effect=_controlled_process_wav):
                    r_start_a = daemon.handle_trigger("toggle", win)
                    self.assertTrue(r_start_a.get("ok"), r_start_a)
                    u_a = daemon.handle_trigger("toggle", win)
                    self.assertTrue(u_a.get("ok"), u_a)
                    seq_a = int(u_a["seq_id"])
                    self.assertTrue(a_gate_entered.wait(timeout=2.0))
                    r_start_b = daemon.handle_trigger("toggle", win)
                    self.assertTrue(r_start_b.get("ok"), r_start_b)
                    u_b = daemon.handle_trigger("toggle", win)
                    self.assertTrue(u_b.get("ok"), u_b)
                    seq_b = int(u_b["seq_id"])

                    # Wait until B finishes Stage 1 + Stage 2 and parks at the commit gate behind A
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        with daemon._lock:
                            b_task = next((t for t in daemon._pipeline_tasks if t.seq_id == seq_b), None)
                            if b_task is not None and b_task.stage == "refining":
                                break
                        time.sleep(0.01)
                    # Let A move from audio gate into Stage 1 ASR where it blocks on release_a
                    a_gate_release.set()
                    self.assertTrue(a_in_stage1.wait(timeout=2.0))
                    self.assertFalse(b_pasted.is_set(), "B must still be blocked behind active A")

                    # Targeted cancel of A while A is still stuck in Stage 1 (handle_cancel waits for A finalize)
                    cancel_res_box: list[dict[str, object]] = []
                    cancel_th = threading.Thread(
                        target=lambda: cancel_res_box.append(daemon.handle_cancel(seq_id=seq_a)),
                        daemon=True,
                    )
                    cancel_th.start()

                    # B must commit IMMEDIATELY without waiting for A to unwind Stage 1!
                    self.assertTrue(
                        b_pasted.wait(timeout=1.5),
                        "B must pass commit gate immediately after A is cancelled in Stage 1",
                    )
                    self.assertEqual(pasted_texts, ["utterance B"])

                    # Now let A unwind and confirm A does not paste or overwrite B's last_result
                    release_a.set()
                    cancel_th.join(timeout=3.0)
                    self.assertFalse(cancel_th.is_alive())
                    self.assertEqual(len(cancel_res_box), 1)
                    self.assertTrue(cancel_res_box[0].get("ok"))
                    deadline_idle = time.monotonic() + 3.0
                    while time.monotonic() < deadline_idle:
                        with daemon._lock:
                            if not daemon._pipeline_tasks and daemon._active_workers == 0:
                                break
                        time.sleep(0.01)
                    self.assertEqual(pasted_texts, ["utterance B"])
                    self.assertEqual(daemon.last_result.get("seq_id"), seq_b)
            finally:
                a_gate_release.set()
                release_a.set()
                daemon.close()
                tracker.close()

    def test_friend_p0_codex_model_word_boundary_and_cache_and_succeeded_fallback_memory(self) -> None:
        """Friend P0: gemini never matched as mini, custom-mini-v1 preserved, cache unified, failed fallback not locked."""
        self.assertFalse(_is_codex_lightweight_model_slug("gemini"))
        self.assertFalse(_is_codex_lightweight_model_slug("gemini-2.5-flash"))
        self.assertFalse(_is_codex_lightweight_model_slug("google/gemini-3.8-flash"))
        self.assertFalse(_is_codex_lightweight_model_slug("minimax-m2"))
        self.assertFalse(_is_codex_lightweight_model_slug("lunar-v1"))
        self.assertTrue(_is_codex_lightweight_model_slug("custom-mini-v1"))
        self.assertTrue(_is_codex_lightweight_model_slug("gpt-5-mini"))
        self.assertTrue(_is_codex_lightweight_model_slug("o4-mini"))
        self.assertTrue(_is_codex_lightweight_model_slug("gpt-6-luna"))

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            codex_dir = home / ".codex"
            codex_dir.mkdir(parents=True)
            env = {"HOME": str(home), "PATH": ""}

            # Missing cache
            self.assertEqual(read_codex_models_cache(env), ("missing", []))
            self.assertEqual(cli_doctor_mod._check_codex_model("gpt-6-luna", env), "models_cache.json not found")

            # Non-regular cache path (directory) -> missing
            (codex_dir / "models_cache.json").mkdir()
            self.assertEqual(read_codex_models_cache(env), ("missing", []))
            (codex_dir / "models_cache.json").rmdir()

            # Empty / invalid JSON / non-list models -> unreadable
            cache = codex_dir / "models_cache.json"
            cache.write_text("", encoding="utf-8")
            self.assertEqual(read_codex_models_cache(env), ("unreadable", []))
            self.assertEqual(cli_doctor_mod._check_codex_model("gpt-6-luna", env), "unreadable models_cache.json")
            cache.write_text("{bad", encoding="utf-8")
            self.assertEqual(read_codex_models_cache(env), ("unreadable", []))
            cache.write_text('{"models": "not-a-list"}', encoding="utf-8")
            self.assertEqual(read_codex_models_cache(env), ("unreadable", []))

            # Cache with gemini-* only -> NEVER picks gemini, falls back to CODEX_PUBLIC_FALLBACK_MODELS[0]
            cache.write_text(
                json.dumps({"models": [{"slug": "gemini-2.5-flash"}, {"slug": "gemini"}, {"slug": "claude-opus"}]}),
                encoding="utf-8",
            )
            self.assertEqual(resolve_codex_default_model(Config(), env), CODEX_PUBLIC_FALLBACK_MODELS[0])
            self.assertIn("NOT in models_cache.json", cli_doctor_mod._check_codex_model("gpt-6-luna", env))
            self.assertEqual(cli_doctor_mod._check_codex_model("gemini-2.5-flash", env), "present in models_cache.json")

            # Cache with gemini-* AND custom-mini-v1 -> picks custom-mini-v1
            cache.write_text(
                json.dumps({"models": [{"slug": "gemini-2.5-flash"}, {"slug": "custom-mini-v1"}]}),
                encoding="utf-8",
            )
            self.assertEqual(resolve_codex_default_model(Config(), env), "custom-mini-v1")

            # Runtime fallback: failed candidate must NOT be memorized; succeeded candidate IS memorized
            (codex_dir / "auth.json").write_text(
                json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "tok-123"}}),
                encoding="utf-8",
            )
            cache.write_text(
                json.dumps({"models": [{"slug": "gemini-2.5-flash"}]}),
                encoding="utf-8",
            )

            seen: list[str] = []
            fail_fallback = {"fail": True}

            def _tx(req: HttpRequest) -> HttpResponse:
                m = json.loads(req.body.decode("utf-8"))["model"]
                seen.append(m)
                if m == CODEX_PUBLIC_FALLBACK_MODELS[0]:
                    return HttpResponse(
                        400,
                        {"content-type": "application/json"},
                        b'{"detail":"The model is not supported when using Codex with a ChatGPT account."}',
                    )
                if fail_fallback["fail"]:
                    return HttpResponse(
                        400,
                        {"content-type": "application/json"},
                        b'{"error":{"code":"model_not_found","message":"The model does not exist"}}',
                    )
                return HttpResponse(200, {}, _sse_ok_bytes("精修成功。"))

            ref = CodexRefiner(Config(refiner=RefinerConfig(provider="codex", max_retries=0)), env=env, transport=_tx)
            try:
                # 1st call: primary fails -> switches to 2nd public fallback (never gemini!) -> 2nd also fails
                r1 = ref.refine("测试失败不锁死")
                self.assertEqual(r1.used_fallback, "asr_draft")
                self.assertNotIn("gemini-2.5-flash", seen)
                self.assertEqual(ref._runtime_fallback_model, "", "failed fallback must NOT be memorized")

                # 2nd call: now fallback succeeds -> memorized for 3rd call
                seen.clear()
                fail_fallback["fail"] = False
                r2 = ref.refine("测试成功后记忆")
                self.assertEqual(r2.used_fallback, "")
                self.assertEqual(r2.model, CODEX_PUBLIC_FALLBACK_MODELS[1])
                self.assertEqual(ref._runtime_fallback_model, CODEX_PUBLIC_FALLBACK_MODELS[1])

                # 3rd call: uses memorized fallback directly
                seen.clear()
                r3 = ref.refine("第三句命中记忆")
                self.assertEqual(r3.used_fallback, "")
                self.assertEqual(seen, [CODEX_PUBLIC_FALLBACK_MODELS[1]])
            finally:
                ref.close()

    def test_friend_p1_http_400_model_classification_decoupled_and_safe_cli_visibility(self) -> None:
        """Friend P1: 400 invalid/unknown/unsupported model -> model_not_found, decoupled from Codex switch, safe CLI display."""
        for msg in (
            "Invalid model specified",
            "Unknown model 'foo'",
            "Unsupported model: bar",
            "Model 'baz' is not allowed for this workspace",
            "Model 'baz' is not enabled",
            "Model 'baz' is not available",
            "No such model",
        ):
            self.assertEqual(
                classify_http_error_category(400, error_message=msg),
                "model_not_found",
                f"expected model_not_found for {msg!r}",
            )
        for code in ("invalid_model", "unknown_model", "unsupported_model", "model_not_allowed"):
            self.assertEqual(classify_http_error_category(400, error_code=code), "model_not_found")
        # Parameter errors must remain bad_request
        self.assertEqual(
            classify_http_error_category(400, error_message="Invalid parameter 'model_temperature'"),
            "bad_request",
        )

        # HUD surfaces explicit model error copy instead of generic failure
        self.assertIn("精修模型不可用", format_refiner_fallback_hud_text("HTTP 400 (model_not_found)", lang="zh"))
        self.assertIn("refiner model error", format_refiner_fallback_hud_text("HTTP 400 (model_not_found)", lang="en"))

        # Decoupling: explicit model_unsupported=False is respected even if summary says HTTP 400 (model_not_found)
        decoupled_err = _RefinerAttemptError(
            "HTTP 400 (model_not_found)",
            http_status=400,
            error_code="model_not_allowed",
            model_unsupported=False,
        )
        self.assertFalse(_is_codex_model_unsupported_error(decoupled_err))

        # Model display sanitization (secret redaction + control char stripping + length cap)
        dirty_model = "my-model\x1b[31m\nsk-1234567890abcdefghijklmnop\t" + ("x" * 120)
        clean_mod = sanitize_model_display(dirty_model)
        self.assertNotIn("\n", clean_mod)
        self.assertNotIn("\x1b", clean_mod)
        self.assertNotIn("sk-1234567890abcdefghijklmnop", clean_mod)
        self.assertLessEqual(len(clean_mod), 80)
        self.assertTrue(clean_mod.endswith("..."))

        # build_pipeline_summary sanitizes refiner_model
        res = PipelineResult(
            ok=True,
            seq_id=7,
            gate=AudioGateResult(passed=True, reason="ok", wav_bytes=b"", duration_sec=1.0, voiced_sec=0.8, rms_dbfs=-20.0, gain_db=0.0),
            asr=AsrResult(text="raw text", provider="dashscope", model="qwen3-asr-flash", latency_ms=100),
            refined=RefinerResult(
                text="raw text",
                provider="codex",
                model="gemini-2.5-flash\nInjected",
                latency_ms=50,
                used_fallback="asr_draft",
                warning="HTTP 400 (model_not_found)",
            ),
            final_text="raw text",
            paste=PasteOutcome(pasted=True, clipboard=True, reason="pasted"),
            total_ms=160,
        )
        summary = build_pipeline_summary(7, res)
        self.assertEqual(summary["refiner_model"], "gemini-2.5-flash Injected")

        # status & history brief render model + whitelisted safe reason, never raw upstream prose
        brief_http = cli_mod._format_last_result_brief(summary)
        self.assertIn("fallback=asr_draft", brief_http)
        self.assertIn("model=gemini-2.5-flash Injected", brief_http)
        self.assertIn("reason=HTTP 400 (model_not_found)", brief_http)

        brief_raw_prose = cli_mod._format_last_result_brief(
            {
                "seq_id": 8,
                "ok": True,
                "delivery_status": "pasted",
                "total_ms": 200,
                "refiner_fallback": "asr_draft",
                "refiner_model": "gpt-5.4-mini",
                "refiner_warning": "SECRET_UPSTREAM_PROSE user private dictation text here",
            }
        )
        self.assertIn("model=gpt-5.4-mini", brief_raw_prose)
        self.assertIn("reason=refiner_error", brief_raw_prose)
        self.assertNotIn("SECRET_UPSTREAM_PROSE", brief_raw_prose)
        self.assertNotIn("private dictation", brief_raw_prose)

        # once --dry-run prints sanitized model & whitelisted reason without leaking raw prose
        with tempfile.TemporaryDirectory() as td:
            wav_p = Path(td) / "sample.wav"
            wav_p.write_bytes(_voiced_wav())
            res_dry = PipelineResult(
                ok=True,
                seq_id=1,
                gate=AudioGateResult(passed=True, reason="ok", wav_bytes=b"", duration_sec=1.0, voiced_sec=0.8, rms_dbfs=-20.0, gain_db=0.0),
                asr=AsrResult(text="hello", provider="dashscope", model="qwen3-asr-flash", latency_ms=80),
                refined=RefinerResult(
                    text="hello",
                    provider="codex",
                    model="bad-model\nline2",
                    latency_ms=40,
                    used_fallback="asr_draft",
                    warning="HTTP 400 (model_not_found)",
                ),
                final_text="hello",
                total_ms=130,
            )
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            with (
                mock.patch("agent_voice_input.daemon_pipeline.run_pipeline_once", return_value=res_dry),
                mock.patch("sys.stderr", err_buf),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = cli_run_mod._run_wav_or_live(
                    wav_file=str(wav_p),
                    audio_source="file",
                    duration=1.0,
                    dry_run=True,
                    title="bash",
                    cfg=Config(),
                    env={"AGENT_VOICE_INPUT_RUNTIME_DIR": td},
                )
            self.assertEqual(rc, 0)
            stderr_txt = err_buf.getvalue()
            self.assertIn("codex/bad-model line2", stderr_txt)
            self.assertIn("fallback=asr_draft", stderr_txt)
            self.assertIn("reason=HTTP 400 (model_not_found)", stderr_txt)

    def test_friend_p1_linux_hotkey_status_and_start_and_template(self) -> None:
        """Friend P1: Linux start/status reuse actual desktop binding query instead of RControl or hardcoded F9."""
        # 1. describe_linux_hotkey_status: custom binding registered on GNOME
        with (
            mock.patch(
                "agent_voice_input.linux_hotkeys.detect_linux_session",
                return_value=LinuxSession(kind="wayland", desktop="gnome", reason="test", wayland_display="wayland-0"),
            ),
            mock.patch(
                "agent_voice_input.linux_hotkeys.get_linux_hotkey_status",
                return_value={
                    "ok": True,
                    "configured": True,
                    "toggle": {"registered": True, "binding": "<Super><Shift>v"},
                    "cancel": {"registered": True, "binding": "<Shift>F9"},
                },
            ),
        ):
            hk_reg = describe_linux_hotkey_status({}, scope="coding")
        self.assertEqual(hk_reg["backend"], "linux_desktop")
        self.assertTrue(hk_reg["configured"])
        self.assertEqual(hk_reg["key"], "<Super><Shift>v")
        self.assertEqual(hk_reg["cancel_key"], "<Shift>F9")

        # 2. _format_status_human renders actual registered binding, never RControl
        lines_reg = cli_mod._format_status_human(
            {"ok": True, "pid": 42, "state": "idle", "hotkey": hk_reg},
            cfg=Config(),
        )
        txt_reg = "\n".join(lines_reg)
        self.assertIn("<Super><Shift>v", txt_reg)
        self.assertIn("GNOME shortcut", txt_reg)
        self.assertNotIn("RControl", txt_reg)

        # 3. Unregistered GNOME -> prompts hotkey setup (never RControl, never hardcoded F9)
        with (
            mock.patch(
                "agent_voice_input.linux_hotkeys.detect_linux_session",
                return_value=LinuxSession(kind="wayland", desktop="gnome", reason="test", wayland_display="wayland-0"),
            ),
            mock.patch(
                "agent_voice_input.linux_hotkeys.get_linux_hotkey_status",
                return_value={"ok": True, "configured": False, "toggle": {"registered": False}, "cancel": {"registered": False}},
            ),
        ):
            hk_unreg = describe_linux_hotkey_status({})
        self.assertFalse(hk_unreg["configured"])
        txt_unreg = "\n".join(
            cli_mod._format_status_human({"ok": True, "pid": 42, "state": "idle", "hotkey": hk_unreg}, cfg=Config())
        )
        self.assertIn("agent-voice-input hotkey setup", txt_unreg)
        self.assertNotIn("RControl", txt_unreg)

        # 4. Non-GNOME/KDE desktop (sway) -> manual_required
        with mock.patch(
            "agent_voice_input.linux_hotkeys.detect_linux_session",
            return_value=LinuxSession(kind="wayland", desktop="other", reason="test", wayland_display="wayland-0"),
        ):
            hk_sway = describe_linux_hotkey_status({})
        self.assertTrue(hk_sway.get("manual_required"))
        txt_sway = "\n".join(
            cli_mod._format_status_human({"ok": True, "pid": 42, "state": "idle", "hotkey": hk_sway}, cfg=Config())
        )
        self.assertIn("toggle", txt_sway)
        self.assertNotIn("RControl", txt_sway)

        # 5. _format_start_hotkey_row for all 3 Linux states
        row_reg = cli_run_mod._format_start_hotkey_row(Config(), hotkey_ready=True, linux_hotkey=hk_reg)
        self.assertIsNotNone(row_reg)
        assert row_reg is not None
        self.assertIn("press <Super><Shift>v", row_reg[1])
        self.assertIn("<Shift>F9 to cancel", row_reg[1])

        row_unreg = cli_run_mod._format_start_hotkey_row(Config(), hotkey_ready=True, linux_hotkey=hk_unreg)
        assert row_unreg is not None
        self.assertIn("agent-voice-input hotkey setup", row_unreg[1])

        row_sway = cli_run_mod._format_start_hotkey_row(Config(), hotkey_ready=True, linux_hotkey=hk_sway)
        assert row_sway is not None
        self.assertIn("agent-voice-input hotkey status", row_sway[1])

        # 6. Daemon status RPC on LinuxPlatform returns zero-subprocess metadata (never spawns gsettings/gdbus)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(parents=True)
            iso_env = {
                "HOME": str(root),
                "CODEX_HOME": str(root / "codex_home"),
                "AGENT_VOICE_INPUT_HOME": str(root / "avi_home"),
            }
            tracker = SessionTracker(home_dir=root, runtime_dir=rt, env=iso_env, proc_root=None)
            plat = LinuxPlatform(
                Config(),
                env=iso_env,
                session=LinuxSession(kind="wayland", desktop="gnome", reason="test", wayland_display="wayland-0"),
            )
            daemon = VoiceInputDaemon(
                Config(),
                env=iso_env,
                runtime_dir=rt,
                platform=plat,
                tracker=tracker,
            )
            try:
                with (
                    mock.patch(
                        "agent_voice_input.linux_hotkeys.describe_linux_hotkey_status",
                        side_effect=AssertionError("status IPC must not spawn hotkey query subprocesses"),
                    ),
                    mock.patch(
                        "subprocess.run",
                        side_effect=AssertionError("status IPC must not spawn subprocesses"),
                    ),
                ):
                    st_resp = daemon.handle_control({"cmd": "status"})
                self.assertEqual(st_resp["hotkey"]["backend"], "linux_desktop")
                self.assertEqual(st_resp["hotkey"]["desktop"], "gnome")
                self.assertEqual(st_resp["hotkey"]["session_kind"], "wayland")
                self.assertIs(st_resp["hotkey"]["live_queried"], False)
            finally:
                daemon.close()
                tracker.close()

        # 7. init config template clarifies Linux desktop uses hotkey setup
        toml_txt = cli_setup_mod._render_init_config_toml()
        self.assertIn("agent-voice-input hotkey setup", toml_txt)

    def test_friend_p2_init_refiner_hint_matches_written_config(self) -> None:
        """Friend P2: init prints Refiner from explain_pipeline_selection even when ASR is not ready."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_dir = root / "codex_home"
            codex_dir.mkdir()
            (codex_dir / "auth.json").write_text(
                json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "tok-sub"}}),
                encoding="utf-8",
            )

            def _run_init(sub: str, extra_args: list[str] | None = None, extra_env: dict[str, str] | None = None) -> str:
                home = root / sub
                home.mkdir(parents=True, exist_ok=True)
                env = {
                    "HOME": str(home),
                    "PATH": "",
                    "CODEX_HOME": str(codex_dir),
                    "WSL_DISTRO_NAME": "Ubuntu",
                }
                if extra_env:
                    env.update(extra_env)
                out = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("sys.stdout", out),
                ):
                    rc = cli_mod.main(["init", *(extra_args or [])])
                self.assertEqual(rc, 0)
                return out.getvalue()

            # 1. ASR not ready + --refiner off + Codex login -> must NOT show codex!
            txt_off = _run_init("case_off", extra_args=["--refiner", "off"])
            self.assertIn("Refiner   off (disabled in config)", txt_off)
            self.assertNotIn("Refiner   codex", txt_off)
            self.assertNotIn("Refiner   auto -> codex", txt_off)

            # 2. ASR not ready + --refiner deepseek + Codex login -> must show deepseek (missing API key)
            txt_ds = _run_init("case_ds", extra_args=["--refiner", "deepseek"])
            self.assertIn("Refiner   deepseek /", txt_ds)
            self.assertIn("missing API key", txt_ds)
            self.assertNotIn("auto -> codex", txt_ds)

            # 3. ASR not ready + default auto + Codex login -> shows auto -> codex
            txt_auto_codex = _run_init("case_auto_codex")
            self.assertIn("Refiner   auto -> codex /", txt_auto_codex)
            self.assertIn("local ChatGPT/Codex login detected", txt_auto_codex)

            # 4. ASR not ready + default auto + VOLCENGINE_API_KEY (no Codex) -> shows auto -> volcengine
            txt_auto_volc = _run_init(
                "case_auto_volc",
                extra_env={"CODEX_HOME": str(root / "empty_codex"), "VOLCENGINE_API_KEY": "sk-volc-test-123"},
            )
            self.assertIn("Refiner   auto -> volcengine /", txt_auto_volc)

            # 5. ASR ready + default auto + Codex login -> shows auto -> codex in pipeline rows
            txt_ready = _run_init(
                "case_ready",
                extra_env={"DEEPSEEK_API_KEY": "sk-ds-ready-123"},
            )
            self.assertIn("Refiner   codex /", txt_ready)
            self.assertIn("auto -> codex", txt_ready)


class TestColdReviewFixes(unittest.TestCase):
    """Targeted regression tests for Batch 1+2 cold-review P1/P2 fixes."""

    def test_p1_1_linux_hotkey_include_conflicts_false_and_cli_status_enrichment(self) -> None:
        """P1-1: describe_linux_hotkey_status skips conflict scan; CLI status human enriches live_queried=False."""
        # 1. describe_linux_hotkey_status passes include_conflicts=False
        with (
            mock.patch(
                "agent_voice_input.linux_hotkeys.detect_linux_session",
                return_value=LinuxSession(kind="wayland", desktop="gnome", reason="test", wayland_display="wayland-0"),
            ),
            mock.patch(
                "agent_voice_input.linux_hotkeys.get_linux_hotkey_status",
                return_value={
                    "ok": True,
                    "configured": True,
                    "toggle": {"registered": True, "binding": "<Super>v", "command_valid": True},
                    "cancel": {"registered": False, "binding": "", "command_valid": False},
                },
            ) as mock_get,
        ):
            res = describe_linux_hotkey_status({}, scope="all")
        self.assertTrue(res["configured"])
        self.assertEqual(res["key"], "<Super>v")
        self.assertIs(mock_get.call_args.kwargs.get("include_conflicts"), False)

        # 2. get_gnome_hotkey_status(..., include_conflicts=False) skips _collect_gnome_existing_bindings
        with (
            mock.patch("agent_voice_input.linux_hotkeys_gnome._resolve_gsettings_bin", return_value="/usr/bin/gsettings"),
            mock.patch(
                "agent_voice_input.linux_hotkeys_gnome._read_custom_keybinding_paths",
                return_value=(True, ["/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/agent-voice-input-toggle/"], ""),
            ),
            mock.patch(
                "agent_voice_input.linux_hotkeys_gnome._read_custom_slot",
                side_effect=[
                    (True, {"name": "AVI", "command": "/usr/bin/env agent-voice-input toggle", "binding": "<Super>v"}),
                    (True, {"name": "", "command": "", "binding": ""}),
                ],
            ),
            mock.patch(
                "agent_voice_input.linux_hotkeys_gnome._is_command_executable_valid",
                return_value=True,
            ),
            mock.patch(
                "agent_voice_input.linux_hotkeys_gnome._collect_gnome_existing_bindings",
                side_effect=AssertionError("conflict scan must not run when include_conflicts=False"),
            ),
        ):
            st_nc = get_gnome_hotkey_status({}, include_conflicts=False)
        self.assertTrue(st_nc["ok"])
        self.assertTrue(st_nc["configured"])
        self.assertEqual(st_nc["conflicts"], [])

        # 3. CLI `status` enriches live_queried=False for human output, while `--json` stays subprocess-free
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            iso_env = {
                "HOME": str(root),
                "CODEX_HOME": str(root / "codex_home"),
                "AGENT_VOICE_INPUT_HOME": str(root / "avi_home"),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(root / "rt"),
            }
            raw_daemon_resp = {
                "ok": True,
                "pid": 123,
                "state": "idle",
                "hotkey": {
                    "backend": "linux_desktop",
                    "desktop": "gnome",
                    "session_kind": "wayland",
                    "trigger_mode": "desktop_shortcut",
                    "scope": "coding",
                    "live_queried": False,
                },
            }
            enriched_hk = {
                "backend": "linux_desktop",
                "desktop": "gnome",
                "session_kind": "wayland",
                "configured": True,
                "key": "<Super><Shift>v",
                "cancel_key": "",
                "command_valid": True,
                "query_failed": False,
                "trigger_mode": "desktop_shortcut",
                "scope": "coding",
            }
            out_human = io.StringIO()
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=dict(raw_daemon_resp)),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.describe_linux_hotkey_status",
                    return_value=enriched_hk,
                ) as mock_desc,
                mock.patch("sys.stdout", out_human),
            ):
                rc_h = cli_mod.main(["status"])
            self.assertEqual(rc_h, 0)
            mock_desc.assert_called_once()
            self.assertIn("<Super><Shift>v", out_human.getvalue())

            out_json = io.StringIO()
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=dict(raw_daemon_resp)),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.describe_linux_hotkey_status",
                    side_effect=AssertionError("--json must not invoke desktop hotkey subprocesses"),
                ),
                mock.patch("sys.stdout", out_json),
            ):
                rc_j = cli_mod.main(["status", "--json"])
            self.assertEqual(rc_j, 0)
            payload_j = json.loads(out_json.getvalue())
            self.assertIs(payload_j["hotkey"]["live_queried"], False)

    def test_p1_2_deepseek_responses_probe_url_matches_production_refiner(self) -> None:
        """P1-2: probe_api_key_refiner_inference passes provider_name=prov so DeepSeek Responses URL matches refiner."""
        proxy_base = "https://proxy.example.test/deepseek/v1/chat/completions?tenant=demo"
        cfg = Config(
            refiner=RefinerConfig(
                provider="deepseek",
                api="responses",
                base_url=proxy_base,
                model="deepseek-chat",
            )
        )
        env = {"DEEPSEEK_API_KEY": "sk-ds-probe-test"}
        creds = resolve_credentials(cfg, env)
        prod_ref = OpenAIResponsesRefiner(cfg, creds, provider_name="deepseek", env=env)
        try:
            prod_url = prod_ref._resolve_endpoint_and_auth().url
        finally:
            prod_ref.close()

        seen_urls: list[str] = []

        def _tx(req: HttpRequest) -> HttpResponse:
            seen_urls.append(req.url)
            return HttpResponse(
                200,
                {},
                b'{"id":"r1","status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}]}',
            )

        st, _, msg = probe_api_key_refiner_inference(
            provider="deepseek",
            cfg=cfg,
            creds=creds,
            env=env,
            base_url=proxy_base,
            api_key="sk-ds-probe-test",
            target_model="deepseek-chat",
            transport=_tx,
            timeout_sec=5.0,
        )
        self.assertEqual(st, "OK", msg)
        self.assertEqual(len(seen_urls), 1)
        self.assertEqual(seen_urls[0], prod_url)
        self.assertEqual(seen_urls[0], "https://proxy.example.test/deepseek/v1/responses?tenant=demo")

    def test_p1_4_redline_blocks_chatgpt_backend_api_probes_with_zero_http_calls(self) -> None:
        """P1-4: never emit non-permitted HTTP GET/POST to chatgpt.com/backend-api/* when using API-key mode."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_home = root / "codex_home"
            codex_home.mkdir()
            (codex_home / "auth.json").write_text(
                json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-codex-apikey-123"}),
                encoding="utf-8",
            )
            env = {
                "HOME": str(root),
                "CODEX_HOME": str(codex_home),
                "AGENT_VOICE_INPUT_HOME": str(root / "avi_home"),
                "OPENAI_API_KEY": "sk-oa-test-123",
            }
            called: list[HttpRequest] = []

            def _forbid_tx(req: HttpRequest) -> HttpResponse:
                called.append(req)
                raise AssertionError(f"forbidden network call: {req.method} {req.url}")

            # 1. Codex api_key mode with residual subscription base_url under --no-infer (allow_inference=False)
            for residual_url in (
                "https://chatgpt.com/backend-api/codex",
                "https://chatgpt.com/backend-api/codex/responses",
            ):
                cfg_codex = Config(
                    refiner=RefinerConfig(provider="codex", base_url=residual_url, model="gpt-5-mini")
                )
                creds_codex = resolve_credentials(cfg_codex, env)
                st_ni, _, msg_ni = cli_ping_mod._probe_stage_ping(
                    stage="refiner",
                    provider="codex",
                    cfg=cfg_codex,
                    creds=creds_codex,
                    env=env,
                    base_url=residual_url,
                    transport=_forbid_tx,
                    cache={},
                    allow_inference=False,
                )
                self.assertEqual(st_ni, "FAIL")
                self.assertIn("refiner.base_url", msg_ni)
                self.assertEqual(called, [])

                # 2. Same residual URL under allow_inference=True also blocked with 0 HTTP calls
                st_live, _, msg_live = cli_ping_mod._probe_stage_ping(
                    stage="refiner",
                    provider="codex",
                    cfg=cfg_codex,
                    creds=creds_codex,
                    env=env,
                    base_url=residual_url,
                    transport=_forbid_tx,
                    cache={},
                    allow_inference=True,
                )
                self.assertEqual(st_live, "FAIL")
                self.assertIn("refiner.base_url", msg_live)
                self.assertEqual(called, [])

            # 3. Non-codex API-key provider pointing at chatgpt.com/backend-api/transcribe (both GET and POST)
            bad_consumer_url = "https://chatgpt.com/backend-api/transcribe"
            cfg_oa = Config(refiner=RefinerConfig(provider="openai", base_url=bad_consumer_url, model="gpt-5-mini"))
            creds_oa = resolve_credentials(cfg_oa, env)
            for allow_inf in (False, True):
                st_oa, _, msg_oa = cli_ping_mod._probe_stage_ping(
                    stage="refiner",
                    provider="openai",
                    cfg=cfg_oa,
                    creds=creds_oa,
                    env=env,
                    base_url=bad_consumer_url,
                    transport=_forbid_tx,
                    cache={},
                    allow_inference=allow_inf,
                )
                self.assertEqual(st_oa, "FAIL")
                self.assertIn("refiner.base_url", msg_oa)
                self.assertEqual(called, [])

    def test_p2_1_codex_account_switch_first_utterance_reselects_model(self) -> None:
        """P2-1: after switching Codex account, the VERY first utterance re-selects model instead of using old fallback."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_home = root / "codex_home"
            codex_home.mkdir()
            (codex_home / "models_cache.json").write_text(
                json.dumps({"models": [{"slug": "gpt-6-luna"}, {"slug": "gpt-5.4-mini"}]}),
                encoding="utf-8",
            )
            auth_file = codex_home / "auth.json"
            auth_file.write_text(
                json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-account-a-1111"}),
                encoding="utf-8",
            )
            env = {
                "HOME": str(root),
                "CODEX_HOME": str(codex_home),
                "AGENT_VOICE_INPUT_HOME": str(root / "avi_home"),
            }
            cfg = Config(refiner=RefinerConfig(provider="codex", model=""))
            creds = resolve_credentials(cfg, env)

            sent_models: list[str] = []

            def _tx(req: HttpRequest) -> HttpResponse:
                body = json.loads(req.body.decode("utf-8"))
                mdl = str(body.get("model") or "")
                sent_models.append(mdl)
                auth_hdr = req.headers.get("Authorization", "")
                # Account A rejects gpt-6-luna so CodexRefiner falls back to gpt-5.4-mini and remembers it
                if "sk-account-a-1111" in auth_hdr and mdl == "gpt-6-luna":
                    return HttpResponse(
                        400,
                        {},
                        b'{"error":{"code":"model_not_found","message":"The model \'gpt-6-luna\' does not exist"}}',
                    )
                return HttpResponse(200, {}, _sse_ok_bytes(f"ok:{mdl}"))

            ref = CodexRefiner(cfg, creds, env=env, transport=_tx, sleep_fn=lambda _s: None)
            try:
                res_a = ref.refine("hello account a")
                self.assertFalse(res_a.used_fallback)
                self.assertEqual(res_a.model, "gpt-5.4-mini")
                self.assertEqual(ref._runtime_fallback_model, "gpt-5.4-mini")

                # Switch auth.json to Account B (bump mtime so cache invalidates)
                auth_file.write_text(
                    json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-account-b-2222"}),
                    encoding="utf-8",
                )
                st_now = auth_file.stat()
                os.utime(auth_file, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 5_000_000_000))

                sent_models.clear()
                res_b = ref.refine("hello account b")
                self.assertFalse(res_b.used_fallback)
                self.assertEqual(sent_models, ["gpt-6-luna"])
                self.assertEqual(res_b.model, "gpt-6-luna")
            finally:
                ref.close()

    def test_p2_2_param_error_404_classification_and_control_char_sanitization(self) -> None:
        """P2-2: parameter errors aren't model_not_found; proxy 404 isn't model rejected; control chars stripped."""
        # 1. Parameter errors mentioning 'model' must NOT be misclassified as model_not_found
        for msg in (
            "Unsupported model parameter: temperature",
            "Invalid model option: top_p",
            "Unknown model field: foo",
            "Model parameter 'temperature' is not supported",
            "Model param 'max_tokens' is invalid",
        ):
            self.assertNotEqual(
                classify_http_error_category(400, error_message=msg),
                "model_not_found",
                f"misclassified {msg!r}",
            )
            self.assertFalse(_is_codex_model_unsupported_text(400, "", msg), f"misclassified {msg!r}")

        # Real model errors still classify as model_not_found
        self.assertEqual(
            classify_http_error_category(400, error_message="Unsupported model: gpt-99"),
            "model_not_found",
        )

        # 2. Proxy HTML 404 and route-only JSON 404 must NOT claim "model '...' rejected", and must strip control chars
        cfg_oa = Config(refiner=RefinerConfig(provider="openai", api="responses", model="gpt-5-mini"))
        env_oa = {"OPENAI_API_KEY": "sk-oa-p22"}
        creds_oa = resolve_credentials(cfg_oa, env_oa)

        st_html, _, msg_html = probe_api_key_refiner_inference(
            provider="openai",
            cfg=cfg_oa,
            creds=creds_oa,
            env=env_oa,
            base_url="https://proxy.example.test/v1",
            api_key="sk-oa-p22",
            target_model="gpt-5-mini",
            transport=lambda _r: HttpResponse(
                404, {}, b"<html>\r\n\t\x1b[31m404 Not Found\x1b[0m\n</html>"
            ),
        )
        self.assertEqual(st_html, "FAIL")
        self.assertNotIn("rejected", msg_html)
        self.assertNotIn("\r", msg_html)
        self.assertNotIn("\n", msg_html)
        self.assertNotIn("\t", msg_html)
        self.assertNotIn("\x1b", msg_html)

        st_route, _, msg_route = probe_api_key_refiner_inference(
            provider="openai",
            cfg=cfg_oa,
            creds=creds_oa,
            env=env_oa,
            base_url="https://proxy.example.test/v1",
            api_key="sk-oa-p22",
            target_model="gpt-5-mini",
            transport=lambda _r: HttpResponse(
                404, {}, b'{"error":{"message":"Route /v1/responses not found"}}'
            ),
        )
        self.assertEqual(st_route, "FAIL")
        self.assertNotIn("rejected", msg_route)

        st_param, _, msg_param = probe_api_key_refiner_inference(
            provider="openai",
            cfg=cfg_oa,
            creds=creds_oa,
            env=env_oa,
            base_url="https://proxy.example.test/v1",
            api_key="sk-oa-p22",
            target_model="gpt-5-mini",
            transport=lambda _r: HttpResponse(
                400, {}, b'{"error":{"message":"Unsupported model parameter: temperature"}}'
            ),
        )
        self.assertEqual(st_param, "FAIL")
        self.assertNotIn("rejected", msg_param)

        # 3. Chat completions proxy 404 vs explicit model error
        cfg_ds = Config(
            refiner=RefinerConfig(provider="deepseek", api="chat-completions", model="deepseek-chat")
        )
        env_ds = {"DEEPSEEK_API_KEY": "sk-ds-p22"}
        creds_ds = resolve_credentials(cfg_ds, env_ds)
        c404_calls: list[object] = []

        def _c404_transport(req: object) -> HttpResponse:
            c404_calls.append(req)
            return HttpResponse(404, {}, b"404 page not found\n")

        st_c404, _, msg_c404 = probe_api_key_refiner_inference(
            provider="deepseek",
            cfg=cfg_ds,
            creds=creds_ds,
            env=env_ds,
            base_url="https://proxy.example.test/v1",
            api_key="sk-ds-p22",
            target_model="deepseek-chat",
            transport=_c404_transport,
        )
        self.assertEqual(len(c404_calls), 1)
        self.assertEqual(st_c404, "FAIL")
        self.assertNotIn("rejected", msg_c404)

        # 4. Gemini JSON 404 (NOT_FOUND) -> model rejected; Gemini non-JSON HTML 404 -> generic HTTP 404
        cfg_gem = Config(refiner=RefinerConfig(provider="gemini", model="gemini-bad-99"))
        env_gem = {"GEMINI_API_KEY": "AIza-gem-p22"}
        creds_gem = resolve_credentials(cfg_gem, env_gem)
        st_g_json, _, msg_g_json = probe_api_key_refiner_inference(
            provider="gemini",
            cfg=cfg_gem,
            creds=creds_gem,
            env=env_gem,
            base_url=cfg_gem.refiner.effective_base_url("gemini"),
            api_key="AIza-gem-p22",
            target_model="gemini-bad-99",
            transport=lambda _r: HttpResponse(
                404,
                {},
                b'{"error":{"code":404,"status":"NOT_FOUND","message":"models/gemini-bad-99 is not found"}}',
            ),
        )
        self.assertEqual(st_g_json, "FAIL")
        self.assertIn("model 'gemini-bad-99' rejected", msg_g_json)

        st_g_html, _, msg_g_html = probe_api_key_refiner_inference(
            provider="gemini",
            cfg=cfg_gem,
            creds=creds_gem,
            env=env_gem,
            base_url=cfg_gem.refiner.effective_base_url("gemini"),
            api_key="AIza-gem-p22",
            target_model="gemini-bad-99",
            transport=lambda _r: HttpResponse(404, {}, b"<html>\nNot Found\n</html>"),
        )
        self.assertEqual(st_g_html, "FAIL")
        self.assertNotIn("rejected", msg_g_html)
        self.assertNotIn("\n", msg_g_html)

    def test_p2_3_linux_hotkey_distinguishes_query_failed_unconfigured_and_invalid_command(self) -> None:
        """P2-3: distinguish query_failed, not configured, and command_valid=False (toggle & cancel) in status & start."""
        gnome_sess = LinuxSession(kind="wayland", desktop="gnome", reason="test", wayland_display="wayland-0")

        # 1. Query failed (ok=False)
        with (
            mock.patch("agent_voice_input.linux_hotkeys.detect_linux_session", return_value=gnome_sess),
            mock.patch(
                "agent_voice_input.linux_hotkeys.get_linux_hotkey_status",
                return_value={"ok": False, "configured": False, "error": "gsettings timed out"},
            ),
        ):
            hk_fail = describe_linux_hotkey_status({})
        self.assertTrue(hk_fail["query_failed"])
        self.assertFalse(hk_fail["configured"])
        txt_fail = "\n".join(
            cli_mod._format_status_human({"ok": True, "pid": 1, "state": "idle", "hotkey": hk_fail}, cfg=Config())
        )
        self.assertIn("query failed", txt_fail)
        self.assertNotIn("not configured", txt_fail)
        row_fail = cli_run_mod._format_start_hotkey_row(Config(), hotkey_ready=True, linux_hotkey=hk_fail)
        assert row_fail is not None
        self.assertIn("query failed", row_fail[1])
        self.assertNotIn("not configured", row_fail[1])

        # 2. Query failed via exception
        with (
            mock.patch("agent_voice_input.linux_hotkeys.detect_linux_session", return_value=gnome_sess),
            mock.patch(
                "agent_voice_input.linux_hotkeys.get_linux_hotkey_status",
                side_effect=RuntimeError("dbus unavailable"),
            ),
        ):
            hk_exc = describe_linux_hotkey_status({})
        self.assertTrue(hk_exc["query_failed"])
        self.assertIn("dbus unavailable", hk_exc.get("error", ""))

        # 3. Command invalid on toggle slot
        with (
            mock.patch("agent_voice_input.linux_hotkeys.detect_linux_session", return_value=gnome_sess),
            mock.patch(
                "agent_voice_input.linux_hotkeys.get_linux_hotkey_status",
                return_value={
                    "ok": True,
                    "configured": True,
                    "toggle": {"registered": True, "binding": "<Super>v", "command_valid": False},
                    "cancel": {"registered": False, "binding": "", "command_valid": False},
                },
            ),
        ):
            hk_bad_cmd = describe_linux_hotkey_status({})
        self.assertTrue(hk_bad_cmd["configured"])
        self.assertFalse(hk_bad_cmd["command_valid"])
        self.assertFalse(hk_bad_cmd["query_failed"])
        txt_bad = "\n".join(
            cli_mod._format_status_human({"ok": True, "pid": 1, "state": "idle", "hotkey": hk_bad_cmd}, cfg=Config())
        )
        self.assertIn("command invalid", txt_bad)
        self.assertIn("agent-voice-input hotkey setup", txt_bad)
        row_bad = cli_run_mod._format_start_hotkey_row(Config(), hotkey_ready=True, linux_hotkey=hk_bad_cmd)
        assert row_bad is not None
        self.assertIn("command invalid", row_bad[1])
        self.assertIn("agent-voice-input hotkey setup", row_bad[1])

        # 4. Command invalid on cancel slot while toggle is valid -> overall command_valid=False
        with (
            mock.patch("agent_voice_input.linux_hotkeys.detect_linux_session", return_value=gnome_sess),
            mock.patch(
                "agent_voice_input.linux_hotkeys.get_linux_hotkey_status",
                return_value={
                    "ok": True,
                    "configured": True,
                    "toggle": {"registered": True, "binding": "<Super>v", "command_valid": True},
                    "cancel": {"registered": True, "binding": "<Shift>F9", "command_valid": False},
                },
            ),
        ):
            hk_bad_cancel = describe_linux_hotkey_status({})
        self.assertTrue(hk_bad_cancel["configured"])
        self.assertFalse(hk_bad_cancel["command_valid"])
        self.assertFalse(hk_bad_cancel["cancel_command_valid"])

        # 5. Raw daemon live_queried=False payload does NOT misreport "not configured"
        txt_unqueried = "\n".join(
            cli_mod._format_status_human(
                {
                    "ok": True,
                    "pid": 1,
                    "state": "idle",
                    "hotkey": {
                        "backend": "linux_desktop",
                        "desktop": "gnome",
                        "session_kind": "wayland",
                        "trigger_mode": "desktop_shortcut",
                        "scope": "all",
                        "live_queried": False,
                    },
                },
                cfg=Config(),
            )
        )
        self.assertNotIn("not configured", txt_unqueried)
        self.assertIn("agent-voice-input hotkey status", txt_unqueried)


if __name__ == "__main__":
    unittest.main()
