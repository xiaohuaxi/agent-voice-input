"""Deterministic unit tests for Phase 3A: unified refine wiring and OperationCancelled unwinding."""
from __future__ import annotations

import math
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input.asr_providers import (  # noqa: E402
    AsrContext,
    AsrResult,
    BaseAsrProvider,
    DoubaoAsrProvider,
    HttpRequest,
    HttpResponse,
)
from agent_voice_input.audio_proc import list_failed_audios, pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.cancel import CancelToken, OperationCancelled  # noqa: E402
from agent_voice_input.config import Config, RefinerConfig, resolve_credentials  # noqa: E402
from agent_voice_input.daemon import VoiceInputDaemon, _CommitSlot, _QueuedUtterance  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    _IsolatedSessionTrackerView,
    _Stage1State,
    run_pipeline_once,
    run_probe_route_request,
)
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner import BaseRefiner, OpenAICompatibleRefiner, RefinerResult  # noqa: E402
from agent_voice_input.session_ctx import SessionMatch, SessionSnapshot, SessionTracker  # noqa: E402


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

    def start_event_listener(self, cb) -> None:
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

            # 2. daemon Stage 2 async slot path (_run_stage2_slot)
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
                st2 = _Stage1State(
                    t_total0=time.monotonic(),
                    win=win,
                    eff_mode="agent",
                    snap=ephemeral_snap,
                    tail_vocabulary=str(kw_once["tail_vocabulary"]),
                    asr_ctx_dialog="prev dialog",
                    asr_res=AsrResult(text="测试草稿", provider="dashscope", model="m", latency_ms=1),
                )
                slot2 = _CommitSlot(task=task2, st=st2)
                daemon2._run_stage2_slot(slot2)
                self.assertIsNone(slot2.exc)
                self.assertEqual(len(ref_stage2.seen_kwargs), 1)
                kw_s2 = ref_stage2.seen_kwargs[0]
                self.assertEqual(kw_s2.get("tail_vocabulary"), kw_once["tail_vocabulary"])
                self.assertEqual(kw_s2["session_key"], "")
                self.assertIsInstance(kw_s2["tracker"], _IsolatedSessionTrackerView)
                self.assertEqual(kw_s2["workspace_cwd"], "/tmp/proj-alpha")
            finally:
                daemon2.close()

            # 3. daemon Stage 1 inline refine path (single_hop ASR where _will_run_stage2_refiner is False)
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
                daemon3._run_stage1_for_utterance(task3)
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
                st = _Stage1State(
                    t_total0=time.monotonic(),
                    win=win,
                    eff_mode="general",
                    asr_res=AsrResult(text="守护草稿", provider="dashscope", model="m", latency_ms=2),
                )
                slot = _CommitSlot(task=task, st=st)
                daemon._stage2_active_count = 1
                daemon._stage2_slots.add(slot)
                # Must absorb OperationCancelled cleanly without propagating out of worker thread
                daemon._run_stage2_slot(slot)
                self.assertIsNone(slot.exc)
                self.assertEqual(st.skipped_reason, "cancelled")
                self.assertTrue(slot.done_evt.is_set())
                self.assertEqual(daemon._stage2_active_count, 0)
                outcome = daemon._finalize_commit_slot(slot)
                self.assertIsNotNone(outcome)
                assert outcome is not None
                summary, _hud, _dur, _beep = outcome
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


if __name__ == "__main__":
    unittest.main()
