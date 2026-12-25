"""Deterministic unit tests for Phase 3A: unified refine wiring and OperationCancelled unwinding."""
from __future__ import annotations

import math
from pathlib import Path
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

from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.asr_doubao import DoubaoAsrProvider  # noqa: E402
from agent_voice_input.http_transport import HttpRequest, HttpResponse  # noqa: E402
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.audio_proc import list_failed_audios, pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.cancel import CancelToken, OperationCancelled  # noqa: E402
from agent_voice_input.config import Config, RefinerConfig, resolve_credentials  # noqa: E402
from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    _IsolatedSessionTrackerView,
    _Stage1State,
    _execute_stage2_refine,
    run_pipeline_once,
    run_probe_route_request,
)
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner import OpenAICompatibleRefiner  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, RefinerResult  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_model import SessionSnapshot  # noqa: E402
from agent_voice_input.workspace_ctx import SessionMatch  # noqa: E402


def _make_voiced_wav(duration_sec: float = 0.8, freq_hz: float = 440.0, amp: int = 12000) -> bytes:
    sr = 16000
    n = int(sr * duration_sec)
    samples = [int(amp * math.sin(2.0 * math.pi * freq_hz * i / sr)) for i in range(n)]
    return pack_pcm16_mono_wav(samples, sample_rate=sr)


class _StaticAsr(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self, text: str = "原始草稿文本", *, single_hop: bool = False) -> None:
        self._text = text
        self.single_hop = single_hop
        self.calls = 0

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | None = None,
        *,
        is_cancelled=None,
        cancel_token: CancelToken | None = None,
    ) -> AsrResult:
        del wav_bytes, context, is_cancelled, cancel_token
        self.calls += 1
        return AsrResult(
            text=self._text,
            provider=self.provider_name,
            model="qwen3-asr-flash",
            latency_ms=5,
            is_single_hop_refined=self.single_hop,
        )


class _SpyRefiner(BaseRefiner):
    provider_name = "openai"

    def __init__(self, *, text: str = "精修结果", on_refine=None) -> None:
        self._text = text
        self._on_refine = on_refine
        self.seen_kwargs: list[dict[str, object]] = []

    def refine(self, asr_input, **kwargs) -> RefinerResult:
        self.seen_kwargs.append(dict(kwargs))
        if self._on_refine is not None:
            return self._on_refine(asr_input, **kwargs)
        return RefinerResult(
            text=self._text,
            provider=self.provider_name,
            model="gpt-test",
            latency_ms=4,
        )


class _MinimalPlatform:
    def __init__(self) -> None:
        self.delivered: list[str] = []

    def start_event_listener(self, cb, *, stop_evt: object = None) -> None:
        del cb

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow(hwnd=101, process="Terminal", title="claude")

    def deliver_text(self, text: str, **kwargs) -> PasteOutcome:
        before_commit = kwargs.get("before_commit")
        if callable(before_commit) and not before_commit():
            return PasteOutcome(False, False, "cancelled", "Terminal", False)
        self.delivered.append(text)
        return PasteOutcome(True, True, "ok", "Terminal", False)

    def show_hud(self, *args, **kwargs) -> None:
        del args, kwargs

    def hide_hud(self, *args, **kwargs) -> None:
        del args, kwargs

    def beep(self, *args, **kwargs) -> None:
        del args, kwargs

    def close(self, *, deadline: float | None = None) -> None:
        del deadline


class TestPhase3AUnifiedRefineWiring(unittest.TestCase):
    def test_daemon_stage1_inline_and_stage2_match_run_pipeline_once_tail_vocabulary_and_ephemeral_isolation(
        self,
    ) -> None:
        voiced = _make_voiced_wav()

        class _FakeTracker:
            home = Path("/tmp")
            last_sync_remote_vetoed = False
            last_sync_target_drifted = False
            last_route_evidence = None

            def __init__(self, snap: SessionSnapshot) -> None:
                self._snap = snap

            def sync_session(self, **_kw) -> SessionSnapshot:
                return self._snap

            def build_asr_context(self, snap, **kw) -> AsrContext:
                del snap, kw
                return AsrContext(
                    hotwords=["QuartzRouter", "TailSymbolAlpha"],
                    dynamic_hotwords=["QuartzRouter", "TailSymbolAlpha"],
                    dialog_text="prev dialog",
                )

            def get_refiner_context(self, session_key: str, **_kw):
                return ([f"ctx:{session_key}"], "")

            def get_state(self, session_key: str):
                return session_key

            def close(self) -> None:
                pass

        ephemeral_snap = SessionSnapshot(
            match=SessionMatch(
                cli="workspace",
                session_id="ws-1",
                jsonl_path="",
                cwd="/tmp/proj-alpha",
                matched_by="remote_cwd_only",
            ),
            generation=1,
            clean_turns=[],
            git_status="",
            hotwords=[],
            byte_offset=0,
        )

        with tempfile.TemporaryDirectory(prefix="avi-p3a-wiring-") as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td}
            rt = Path(td) / "rt"
            rt.mkdir()
            win = ForegroundWindow(hwnd=101, process="Terminal", title="claude")

            # 1. run_pipeline_once baseline
            ref_once = _SpyRefiner()
            tr_once = _FakeTracker(ephemeral_snap)
            res_once = run_pipeline_once(
                voiced,
                cfg=Config(refiner=RefinerConfig(provider="openai")),
                tracker=tr_once,  # type: ignore[arg-type]
                asr_provider=_StaticAsr("测试草稿"),
                refiner=ref_once,
                origin_window=win,
                audio_source="file",
                dry_run=True,
                env=env,
                mode="agent",
            )
            self.assertTrue(res_once.ok)
            self.assertEqual(len(ref_once.seen_kwargs), 1)
            kw_once = ref_once.seen_kwargs[0]
            self.assertIn("QuartzRouter", str(kw_once.get("tail_vocabulary") or ""))
            self.assertIn("TailSymbolAlpha", str(kw_once.get("tail_vocabulary") or ""))
            self.assertEqual(kw_once["session_key"], "")
            self.assertIsInstance(kw_once["tracker"], _IsolatedSessionTrackerView)
            self.assertEqual(kw_once["workspace_cwd"], "/tmp/proj-alpha")

            # 2. daemon linear utterance worker path (two-hop Stage 1 + Stage 2 via run_utterance)
            ref_stage2 = _SpyRefiner()
            plat2 = _MinimalPlatform()
            daemon2 = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="openai")),
                platform=plat2,
                tracker=_FakeTracker(ephemeral_snap),  # type: ignore[arg-type]
                asr_provider=_StaticAsr("测试草稿"),
                refiner=ref_stage2,
                runtime_dir=rt,
                env=env,
            )
            try:
                task2 = _QueuedUtterance(seq_id=1, raw_wav=voiced, audio_source="live", origin_win=win)
                with daemon2._commit_cv:
                    daemon2._pipeline_tasks.append(task2)
                daemon2.run_utterance(task2)
                self.assertEqual(len(ref_stage2.seen_kwargs), 1)
                kw_s2 = ref_stage2.seen_kwargs[0]
                self.assertEqual(kw_s2.get("tail_vocabulary"), kw_once["tail_vocabulary"])
                self.assertEqual(kw_s2["session_key"], "")
                self.assertIsInstance(kw_s2["tracker"], _IsolatedSessionTrackerView)
                self.assertEqual(kw_s2["workspace_cwd"], "/tmp/proj-alpha")
            finally:
                daemon2.close()

            # 3. daemon linear utterance worker path (single_hop ASR where _will_run_stage2_refiner is False)
            ref_inline = _SpyRefiner()
            plat3 = _MinimalPlatform()
            daemon3 = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="openai", force_on_single_hop=False)),
                platform=plat3,
                tracker=_FakeTracker(ephemeral_snap),  # type: ignore[arg-type]
                asr_provider=_StaticAsr("单跳直出文本", single_hop=True),
                refiner=ref_inline,
                runtime_dir=rt,
                env=env,
            )
            try:
                task3 = _QueuedUtterance(seq_id=2, raw_wav=voiced, audio_source="live", origin_win=win)
                with daemon3._commit_cv:
                    daemon3._pipeline_tasks.append(task3)
                daemon3.run_utterance(task3)
                self.assertEqual(len(ref_inline.seen_kwargs), 1)
                kw_in = ref_inline.seen_kwargs[0]
                self.assertEqual(kw_in.get("tail_vocabulary"), kw_once["tail_vocabulary"])
                self.assertEqual(kw_in["session_key"], "")
                self.assertIsInstance(kw_in["tracker"], _IsolatedSessionTrackerView)
                self.assertEqual(kw_in["workspace_cwd"], "/tmp/proj-alpha")
            finally:
                daemon3.close()


class TestPhase3AOperationCancelledUnwinding(unittest.TestCase):
    def test_stage1_context_cancel_unwinds_skips_hotwords_asr_refiner_and_stashes_failed_wav(self) -> None:
        voiced = _make_voiced_wav()
        tok = CancelToken()
        asr_spy = _StaticAsr("不应被调用")
        ref_spy = _SpyRefiner()
        delivered: list[str] = []

        class _CancellingTracker:
            home = Path("/tmp")
            last_sync_remote_vetoed = False
            last_sync_target_drifted = False
            last_route_evidence = None

            def sync_session(self, **_kw):
                tok.cancel("cancelled")
                raise OperationCancelled("cancelled")

            def build_asr_context(self, *_a, **_kw):
                raise AssertionError("build_asr_context must not run after OperationCancelled")

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory(prefix="avi-p3a-ctx-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td}
            with mock.patch(
                "agent_voice_input.daemon_pipeline.load_hotwords_table",
                side_effect=AssertionError("load_hotwords_table must not run after OperationCancelled"),
            ):
                res = run_pipeline_once(
                    voiced,
                    cfg=Config(refiner=RefinerConfig(provider="openai")),
                    tracker=_CancellingTracker(),  # type: ignore[arg-type]
                    asr_provider=asr_spy,
                    refiner=ref_spy,
                    origin_window=ForegroundWindow(hwnd=1, process="Terminal", title="claude"),
                    audio_source="avfoundation",
                    cancel_token=tok,
                    deliver_fn=lambda txt, _w: (delivered.append(txt), PasteOutcome(True, True, "ok"))[1],
                    runtime_dir=rt,
                    env=env,
                    mode="agent",
                )
            self.assertFalse(res.ok)
            self.assertEqual(res.skipped_reason, "cancelled")
            self.assertEqual(res.final_text, "")
            self.assertEqual(asr_spy.calls, 0)
            self.assertEqual(len(ref_spy.seen_kwargs), 0)
            self.assertEqual(delivered, [])
            self.assertTrue(res.saved_audio, "valid post-gate audio cancelled by user must be stashed in failed/")
            self.assertEqual(len(list_failed_audios(rt)), 1)

    def test_doubao_asr_cancel_raises_operation_cancelled_and_unwinds_pipeline_cleanly(self) -> None:
        voiced = _make_voiced_wav()
        cfg = Config(refiner=RefinerConfig(provider="off"))
        cfg.asr.provider = "doubao"
        cfg.asr.timeout_sec = 10.0
        env = {"DOUBAO_ASR_APP_ID": "app-1", "DOUBAO_ASR_API_KEY": "tok-1"}
        creds = resolve_credentials(cfg, env)

        # 1. Direct DoubaoAsrProvider.transcribe raises OperationCancelled instead of fake empty AsrResult
        tok_direct = CancelToken()
        tok_direct.cancel("user_cancelled")
        prov_direct = DoubaoAsrProvider(
            cfg,
            creds,
            env=env,
            transport=lambda _req: (_ for _ in ()).throw(AssertionError("transport must not be called")),
        )
        with self.assertRaises(OperationCancelled) as cm_db:
            prov_direct.transcribe(voiced, cancel_token=tok_direct)
        self.assertEqual(cm_db.exception.reason, "user_cancelled")

        # 2. Mid-flight cancel during Doubao /flash unwinds run_pipeline_once and stashes failed/
        tok_pipe = CancelToken()
        ref_spy = _SpyRefiner()
        delivered: list[str] = []

        def _cancelling_flash(_req: HttpRequest) -> HttpResponse:
            tok_pipe.cancel("cancelled")
            raise RuntimeError("socket closed by abort")

        prov_pipe = DoubaoAsrProvider(cfg, creds, env=env, transport=_cancelling_flash)
        with tempfile.TemporaryDirectory(prefix="avi-p3a-db-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            res = run_pipeline_once(
                voiced,
                cfg=Config(refiner=RefinerConfig(provider="openai")),
                asr_provider=prov_pipe,
                refiner=ref_spy,
                origin_window=ForegroundWindow(hwnd=1, process="WeChat", title="Alice"),
                audio_source="avfoundation",
                cancel_token=tok_pipe,
                deliver_fn=lambda txt, _w: (delivered.append(txt), PasteOutcome(True, True, "ok"))[1],
                runtime_dir=rt,
                env={**env, "HOME": td, "AGENT_VOICE_INPUT_HOME": td},
                mode="general",
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.skipped_reason, "cancelled")
            self.assertEqual(res.final_text, "")
            self.assertEqual(len(ref_spy.seen_kwargs), 0)
            self.assertEqual(delivered, [])
            self.assertTrue(res.saved_audio)
            self.assertEqual(len(list_failed_audios(rt)), 1)

    def test_refiner_retry_loop_operation_cancelled_bypasses_asr_draft_fallback_while_http_500_still_falls_back(
        self,
    ) -> None:
        voiced = _make_voiced_wav()
        env = {"OPENAI_API_KEY": "sk-test-key"}
        cfg_ref = Config(refiner=RefinerConfig(provider="openai", max_retries=1, timeout_sec=10.0))
        creds = resolve_credentials(cfg_ref, env)

        # 1. Control case: HTTP 500 error still falls back in-place to asr_draft and delivers cleanly
        delivered_500: list[str] = []
        ref_500 = OpenAICompatibleRefiner(
            cfg_ref,
            creds,
            env=env,
            transport=lambda _req: HttpResponse(500, {"content-type": "application/json"}, b'{"error":"boom"}'),
            sleep_fn=lambda _s: None,
        )
        with tempfile.TemporaryDirectory(prefix="avi-p3a-500-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            res_500 = run_pipeline_once(
                voiced,
                cfg=cfg_ref,
                creds=creds,
                asr_provider=_StaticAsr("保底识别草稿"),
                refiner=ref_500,
                origin_window=ForegroundWindow(hwnd=1, process="WeChat", title="Alice"),
                audio_source="avfoundation",
                deliver_fn=lambda txt, _w: (delivered_500.append(txt), PasteOutcome(True, True, "ok"))[1],
                runtime_dir=rt,
                env={**env, "HOME": td, "AGENT_VOICE_INPUT_HOME": td},
                mode="general",
            )
            self.assertTrue(res_500.ok)
            self.assertIsNotNone(res_500.refined)
            assert res_500.refined is not None
            self.assertEqual(res_500.refined.used_fallback, "asr_draft")
            self.assertEqual(res_500.final_text, "保底识别草稿")
            self.assertEqual(delivered_500, ["保底识别草稿"])

        # 2. Cancel case: OperationCancelled inside retry loop bypasses broad `except Exception` ->
        #    MUST NOT fall back to asr_draft or paste, and MUST stash valid audio in failed/.
        tok = CancelToken()
        delivered_cancel: list[str] = []

        def _cancel_in_transport(_req: HttpRequest) -> HttpResponse:
            tok.cancel("cancelled")
            raise OperationCancelled("cancelled")

        ref_cancel = OpenAICompatibleRefiner(
            cfg_ref,
            creds,
            env=env,
            transport=_cancel_in_transport,
            sleep_fn=lambda _s: None,
        )
        with tempfile.TemporaryDirectory(prefix="avi-p3a-rcancel-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            res_c = run_pipeline_once(
                voiced,
                cfg=cfg_ref,
                creds=creds,
                asr_provider=_StaticAsr("绝不能被降级贴出的草稿"),
                refiner=ref_cancel,
                origin_window=ForegroundWindow(hwnd=1, process="WeChat", title="Alice"),
                audio_source="avfoundation",
                cancel_token=tok,
                deliver_fn=lambda txt, _w: (delivered_cancel.append(txt), PasteOutcome(True, True, "ok"))[1],
                runtime_dir=rt,
                env={**env, "HOME": td, "AGENT_VOICE_INPUT_HOME": td},
                mode="general",
            )
            self.assertFalse(res_c.ok)
            self.assertEqual(res_c.skipped_reason, "cancelled")
            self.assertEqual(res_c.final_text, "")
            self.assertEqual(delivered_cancel, [])
            self.assertTrue(res_c.saved_audio)
            self.assertEqual(len(list_failed_audios(rt)), 1)

    def test_daemon_stage2_slot_absorbs_operation_cancelled_and_preserves_shutdown_vs_user_cancel_stash(
        self,
    ) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        def _raise_cancel_on_refine(_asr, *, cancel_token: CancelToken | None = None, **_kw):
            assert cancel_token is not None
            cancel_token.cancel("cancelled")
            raise OperationCancelled("cancelled")

        with tempfile.TemporaryDirectory(prefix="avi-p3a-daemon-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td}
            plat = _MinimalPlatform()
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="openai")),
                platform=plat,
                asr_provider=_StaticAsr("守护草稿"),
                refiner=_SpyRefiner(on_refine=_raise_cancel_on_refine),
                runtime_dir=rt,
                env=env,
            )
            try:
                task = _QueuedUtterance(seq_id=10, raw_wav=voiced, audio_source="avfoundation", origin_win=win)
                with daemon._commit_cv:
                    daemon._pipeline_tasks.append(task)
                # Must absorb OperationCancelled cleanly without propagating out of worker thread
                daemon.run_utterance(task)
                self.assertTrue(task.commit_done)
                self.assertEqual(daemon._raw_pending_count_locked(), 0)
                summary = daemon.last_result
                self.assertEqual(summary.get("seq_id"), 10)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["skipped_reason"], "cancelled")
                self.assertTrue(summary.get("saved_audio"))
                self.assertEqual(plat.delivered, [])
                self.assertEqual(len(list_failed_audios(rt)), 1)
            finally:
                daemon.close()

    def test_hard_boundaries_post_commit_irreversible_shutdown_no_stash_and_probe_route_cancel(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=1, process="WeChat", title="Alice")

        with tempfile.TemporaryDirectory(prefix="avi-p3a-bounds-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td}

            # 1. Hard boundary 1: once try_commit() succeeds, cancel during delivery cannot interrupt paste
            tok_commit = CancelToken()
            cancel_ret_during_paste: list[bool] = []
            delivered: list[str] = []

            def _deliver_after_commit(txt: str, _w: ForegroundWindow) -> PasteOutcome:
                cancel_ret_during_paste.append(tok_commit.cancel("cancelled"))
                delivered.append(txt)
                return PasteOutcome(True, True, "ok", "WeChat", False)

            res_ok = run_pipeline_once(
                voiced,
                cfg=Config(refiner=RefinerConfig(provider="off")),
                asr_provider=_StaticAsr("已提交必须落字"),
                origin_window=win,
                audio_source="avfoundation",
                cancel_token=tok_commit,
                deliver_fn=_deliver_after_commit,
                runtime_dir=rt,
                env=env,
                mode="general",
            )
            self.assertTrue(res_ok.ok)
            self.assertEqual(cancel_ret_during_paste, [False])
            self.assertTrue(tok_commit.is_committed())
            self.assertEqual(delivered, ["已提交必须落字"])

            # 2. Hard boundary 2: shutdown cancellation MUST NOT stash failed/ WAV
            tok_shut = CancelToken()

            class _ShutdownAsr(BaseAsrProvider):
                provider_name = "dashscope"

                def __init__(self) -> None:
                    pass

                def transcribe(self, *_a, **_kw) -> AsrResult:
                    tok_shut.cancel("shutdown")
                    raise OperationCancelled("shutdown")

            res_shut = run_pipeline_once(
                voiced,
                cfg=Config(refiner=RefinerConfig(provider="off")),
                asr_provider=_ShutdownAsr(),
                origin_window=win,
                audio_source="avfoundation",
                cancel_token=tok_shut,
                dry_run=True,
                runtime_dir=rt,
                env=env,
                mode="general",
            )
            self.assertFalse(res_shut.ok)
            self.assertEqual(res_shut.skipped_reason, "shutdown")
            self.assertEqual(res_shut.saved_audio, "")
            self.assertEqual(list_failed_audios(rt), [])

            # 3. Hard boundary 5: probe_route translates OperationCancelled into clean IPC dict
            tok_probe = CancelToken()
            tok_probe.cancel("shutdown")
            tr = SessionTracker(home_dir=Path(td), runtime_dir=rt, env=env)
            try:
                probe_resp = run_probe_route_request(
                    {"process": "Terminal", "title": "claude"},
                    cfg=Config(),
                    env=env,
                    probe_tracker=tr,
                    platform=None,
                    known_cwds_snap=(),
                    cancel_fn=tok_probe.is_cancelled,
                    cancel_token=tok_probe,
                )
            finally:
                tr.close()
            self.assertEqual(probe_resp, {"ok": False, "error": "daemon stopping"})

    def test_deliver_fn_cancel_during_same_window_verifier_aborts_before_commit(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=42, process="Codex", title="Thread A")

        with tempfile.TemporaryDirectory(prefix="avi-p3a-vfy-cancel-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td}

            # 1. Cancel arriving while same_window_verifier runs must win before try_commit() / deliver_fn
            tok = CancelToken()
            verifier_entered = threading.Event()
            cancel_done = threading.Event()
            cancel_ret: list[bool] = []
            delivered: list[str] = []
            verifier_calls = 0

            def _canceller() -> None:
                self.assertTrue(verifier_entered.wait(timeout=3.0))
                cancel_ret.append(tok.cancel("cancelled"))
                cancel_done.set()

            def _blocking_verifier(_cur_win: ForegroundWindow) -> bool:
                nonlocal verifier_calls
                verifier_calls += 1
                verifier_entered.set()
                self.assertTrue(cancel_done.wait(timeout=3.0))
                return True

            class _FgPlatform:
                def get_foreground_window(self) -> ForegroundWindow:
                    return win

            canceller_thread = threading.Thread(target=_canceller, daemon=True)
            canceller_thread.start()
            try:
                with mock.patch(
                    "agent_voice_input.daemon_pipeline._make_desktop_same_window_verifier",
                    return_value=_blocking_verifier,
                ):
                    res = run_pipeline_once(
                        voiced,
                        cfg=Config(refiner=RefinerConfig(provider="off")),
                        asr_provider=_StaticAsr("验证期间取消绝不能落字"),
                        platform=_FgPlatform(),
                        origin_window=win,
                        audio_source="avfoundation",
                        cancel_token=tok,
                        deliver_fn=lambda txt, _w: (
                            delivered.append(txt),
                            PasteOutcome(True, True, "ok", "Codex", False),
                        )[1],
                        runtime_dir=rt,
                        env=env,
                        mode="general",
                    )
            finally:
                cancel_done.set()
                canceller_thread.join(timeout=3.0)

            self.assertEqual(verifier_calls, 1)
            self.assertEqual(cancel_ret, [True])
            self.assertFalse(tok.is_committed())
            self.assertEqual(delivered, [])
            self.assertFalse(res.ok)
            self.assertEqual(res.skipped_reason, "cancelled")
            self.assertTrue(res.saved_audio)
            self.assertEqual(len(list_failed_audios(rt)), 1)

            # 2. Pre-cancelled token entering deliver_fn branch skips verifier factory and deliver_fn altogether
            tok_pre = CancelToken()
            asr_pre = _StaticAsr("预取消草稿")
            refiner_pre = _SpyRefiner(text="预取消精修文本")
            stage2_returns: list[str] = []
            pre_verifier_calls = 0
            pre_delivered: list[str] = []

            def _should_not_verify(_cur_win: ForegroundWindow) -> bool:
                nonlocal pre_verifier_calls
                pre_verifier_calls += 1
                return True

            def _stage2_then_cancel(*args, **kwargs) -> RefinerResult:
                ref_res = _execute_stage2_refine(*args, **kwargs)
                stage2_returns.append(ref_res.text)
                tok_pre.cancel("cancelled")
                return ref_res

            with (
                mock.patch(
                    "agent_voice_input.daemon_pipeline._execute_stage2_refine",
                    side_effect=_stage2_then_cancel,
                ),
                mock.patch(
                    "agent_voice_input.daemon_pipeline._make_desktop_same_window_verifier",
                    return_value=_should_not_verify,
                ) as mock_make_verifier,
            ):
                res_pre = run_pipeline_once(
                    voiced,
                    cfg=Config(refiner=RefinerConfig(provider="openai")),
                    asr_provider=asr_pre,
                    refiner=refiner_pre,
                    platform=_FgPlatform(),
                    origin_window=win,
                    audio_source="avfoundation",
                    cancel_token=tok_pre,
                    deliver_fn=lambda txt, _w: (
                        pre_delivered.append(txt),
                        PasteOutcome(True, True, "ok", "Codex", False),
                    )[1],
                    runtime_dir=rt,
                    env=env,
                    mode="general",
                )
            self.assertEqual(asr_pre.calls, 1)
            self.assertEqual(len(refiner_pre.seen_kwargs), 1)
            self.assertEqual(stage2_returns, ["预取消精修文本"])
            self.assertIsNotNone(res_pre.asr)
            assert res_pre.asr is not None
            self.assertEqual(res_pre.asr.text, "预取消草稿")
            self.assertIsNotNone(res_pre.refined)
            assert res_pre.refined is not None
            self.assertEqual(res_pre.refined.text, "预取消精修文本")
            self.assertEqual(res_pre.error, "")
            mock_make_verifier.assert_not_called()
            self.assertEqual(pre_verifier_calls, 0)
            self.assertEqual(pre_delivered, [])
            self.assertFalse(tok_pre.is_committed())
            self.assertFalse(res_pre.ok)
            self.assertEqual(res_pre.skipped_reason, "cancelled")

    def test_shutdown_stop_and_recorder_lost_fire_origin_cancel_outside_commit_cv(self) -> None:
        """P1-1: normal stop and recorder_lost shutdown aborts must fire origin_tok.cancel outside _commit_cv."""
        voiced = _make_voiced_wav(duration_sec=0.8)

        class _ShutdownDuringStopPlatform(_MinimalPlatform):
            def __init__(self) -> None:
                super().__init__()
                self.on_stop_hook = None
                self.last_audio_error = ""
                self._last_stop_recorder_lost = False

            def start_recording(self, **_kw) -> str:
                return "live"

            def stop_recording(self, **_kw) -> tuple[bytes, str]:
                if callable(self.on_stop_hook):
                    self.on_stop_hook()
                return voiced, "live"

            def cancel_recording(self, **_kw) -> None:
                pass

        for mode in ("normal_stop", "recorder_lost"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix=f"avi-p11-{mode}-") as td:
                env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td}
                rt = Path(td) / "rt"
                rt.mkdir()
                plat = _ShutdownDuringStopPlatform()
                daemon = VoiceInputDaemon(
                    Config(refiner=RefinerConfig(provider="off")),
                    platform=plat,
                    asr_provider=_StaticAsr("测试文本"),
                    runtime_dir=rt,
                    env=env,
                )
                try:
                    origin_tok = CancelToken()
                    lock_states: list[bool] = []
                    reasons: list[str] = []

                    def _on_origin_cancel() -> None:
                        # _commit_cv shares daemon._lock (non-reentrant Lock); acquire(False)
                        # succeeds if and only if _commit_cv has already been released.
                        acquired = daemon._lock.acquire(blocking=False)
                        if acquired:
                            daemon._lock.release()
                        lock_states.append(acquired)
                        reasons.append(origin_tok.reason)

                    origin_tok.register_abort(_on_origin_cancel)
                    cur_seq = 11
                    with daemon._commit_cv:
                        daemon._recording_active = True
                        daemon._recording_seq_id = cur_seq
                        daemon._rec_seq_id = cur_seq
                        daemon._capture_phase = "live"
                        daemon._origin_cancel_token = origin_tok
                        daemon._origin_win = ForegroundWindow(hwnd=101, process="Terminal", title="claude")

                    plat.on_stop_hook = daemon._stop_evt.set

                    if mode == "normal_stop":
                        res = daemon._exec_trigger_stop_on_lane(
                            cur_seq=cur_seq,
                            expected_seq_id=None,
                            auto_stop_start_ts=0.0,
                            stop_reason="manual",
                            eff_no_paste=False,
                            eff_silent=True,
                            started_silent=True,
                            rec_cnt=0,
                            rec_gap=0,
                            origin_probe_snap=None,
                            origin_tok_snap=origin_tok,
                            win_snap=ForegroundWindow(hwnd=101, process="Terminal", title="claude"),
                            origin_shim_id_snap=0,
                        )
                    else:
                        res = daemon._exec_recorder_lost_on_lane(seq_id=cur_seq)

                    self.assertFalse(res.get("ok"))
                    self.assertEqual(res.get("ignored"), "stopping")
                    self.assertTrue(origin_tok.is_cancelled())
                    self.assertEqual(reasons, ["shutdown"])
                    self.assertEqual(
                        lock_states,
                        [True],
                        f"{mode}: origin cancel callback ran while _commit_cv/_lock was still held!",
                    )
                finally:
                    daemon.close()


if __name__ == "__main__":
    unittest.main()
