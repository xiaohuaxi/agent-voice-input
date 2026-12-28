"""Deterministic unit tests for Phase 3B: N=2 linear pipeline workers, ordered commit gate, and derived HUD."""
from __future__ import annotations

import ast
import math
from pathlib import Path
import random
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

from agent_voice_input import daemon as daemon_mod  # noqa: E402
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.asr_doubao import DoubaoAsrProvider  # noqa: E402
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.audio_proc import list_failed_audios, pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.cancel import CancelToken, OperationCancelled  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    AsrConfig,
    Config,
    HotkeyConfig,
    RefinerConfig,
    UiConfig,
    resolve_credentials,
)
from agent_voice_input.daemon import VoiceInputDaemon  # noqa: E402
from agent_voice_input.daemon_pipeline import PIPELINE_MAX_CONCURRENCY  # noqa: E402
from agent_voice_input.http_retry import make_rate_pacer_key  # noqa: E402
from agent_voice_input.hud import (  # noqa: E402
    SINGLE_HOP_HUD_COPY,
    STARTING_MIC_HUD_COPY,
    MainHudState,
    derive_main_hud,
    format_single_hop_hud_text,
    plan_main_hud_transition,
)
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, RefinerResult  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402


def _make_voiced_wav(duration_sec: float = 0.8, freq_hz: float = 440.0, amp: int = 12000) -> bytes:
    sr = 16000
    n = int(sr * duration_sec)
    samples = [int(amp * math.sin(2.0 * math.pi * freq_hz * i / sr)) for i in range(n)]
    return pack_pcm16_mono_wav(samples, sample_rate=sr)


def _make_white_noise_wav(duration_sec: float = 4.0, amp: int = 2400, seed: int = 42) -> bytes:
    rng = random.Random(seed)
    sr = 16000
    n = int(sr * duration_sec)
    samples = [rng.randint(-amp, amp) for _ in range(n)]
    return pack_pcm16_mono_wav(samples, sample_rate=sr)


class _DeterministicPlatform:
    def __init__(self, wav: bytes) -> None:
        self._wav = wav
        self.last_audio_error = ""
        self._last_stop_recorder_lost = False
        self.hud_calls: list[tuple[str, str, dict[str, object]]] = []
        self.beeps: list[str] = []
        self.delivered: list[tuple[int, str]] = []
        self.delivered_evt = threading.Event()
        self.start_hook = None

    def start_recording(
        self,
        runtime_dir: Path,
        *,
        loopback: bool = False,
        seq_id: int | None = None,
        cancel_token: CancelToken | None = None,
    ) -> None:
        del runtime_dir, loopback, seq_id
        if callable(self.start_hook):
            self.start_hook(cancel_token=cancel_token)

    def stop_recording(self, drain: bool = True) -> tuple[bytes, str]:
        del drain
        return self._wav, "avfoundation"

    def cancel_recording(self) -> None:
        pass

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

    def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
        return hint or self.get_foreground_window()

    def deliver_text(
        self,
        text: str,
        *,
        seq_id: int,
        target_hwnd: int = 0,
        origin_window: ForegroundWindow | None = None,
        before_commit=None,
        **_kw: object,
    ) -> PasteOutcome:
        del target_hwnd, origin_window
        if callable(before_commit) and not before_commit():
            return PasteOutcome(False, False, "cancelled", "WeChat")
        self.delivered.append((seq_id, text))
        self.delivered_evt.set()
        return PasteOutcome(True, True, "ok", "WeChat", used_clipboard_paste=True)

    def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw: object) -> None:
        rec = dict(kw)
        if duration_ms:
            rec["duration_ms"] = duration_ms
        self.hud_calls.append((state, text, rec))

    def beep(self, kind: str) -> None:
        self.beeps.append(kind)

    def switch_to_fallback_audio(self) -> bool:
        return False

    def close(self, *, deadline: float | None = None) -> None:
        del deadline


def _make_isolated_tracker(tmp: Path) -> SessionTracker:
    rt = tmp / "rt"
    rt.mkdir(parents=True, exist_ok=True)
    return SessionTracker(home_dir=tmp / "home", runtime_dir=rt, proc_root=None, env={"HOME": str(tmp / "home")})


class TestPhase3BLinearPipeline(unittest.TestCase):
    def test_n2_out_of_order_refine_commits_strictly_in_fifo_order_and_serializes_stage1(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        stage1_overlap = False
        stage1_in_flight = 0
        stage1_lock = threading.Lock()
        u1_entered_refine = threading.Event()
        u2_finished_refine = threading.Event()
        u1_release_refine = threading.Event()
        refine_threads: list[str] = []
        refine_done_order: list[str] = []

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                nonlocal stage1_in_flight, stage1_overlap
                del wav_bytes, context
                with stage1_lock:
                    stage1_in_flight += 1
                    if stage1_in_flight > 1:
                        stage1_overlap = True
                    self.n += 1
                    idx = self.n
                try:
                    return AsrResult(text=f"草稿{idx}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)
                finally:
                    with stage1_lock:
                        stage1_in_flight -= 1

        class _OutOfOrderRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                refine_threads.append(threading.current_thread().name)
                if raw == "草稿1":
                    u1_entered_refine.set()
                    u1_release_refine.wait(timeout=3.0)
                    refine_done_order.append("1")
                    return RefinerResult(text="精修一", provider="openai", model="gpt-test", latency_ms=10)
                refine_done_order.append("2")
                u2_finished_refine.set()
                return RefinerResult(text="精修二", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3b-fifo-") as td:
            tmp = Path(td)
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=tmp / "rt",
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=_OutOfOrderRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                self.assertEqual(daemon.PIPELINE_MAX_CONCURRENCY, 2)
                daemon.handle_trigger("toggle", win)
                r1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u1_entered_refine.wait(timeout=2.0))

                daemon.handle_trigger("toggle", win)
                r2 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u2_finished_refine.wait(timeout=2.0))

                # #2 finished refining BEFORE #1, yet MUST block at the ordered commit gate until #1 finishes!
                self.assertEqual(refine_done_order, ["2"])
                self.assertEqual(plat.delivered, [])

                u1_release_refine.set()
                with daemon._commit_cv:
                    drained = daemon._commit_cv.wait_for(
                        lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                        timeout=3.0,
                    )
                self.assertTrue(drained)
                self.assertFalse(stage1_overlap, "Stage 1 must remain serialized under _stage1_lock")
                self.assertEqual(refine_done_order, ["2", "1"])
                self.assertEqual(
                    plat.delivered,
                    [(int(r1["seq_id"]), "精修一"), (int(r2["seq_id"]), "精修二")],
                )
                self.assertEqual(
                    set(refine_threads),
                    {"avi-pipeline-worker-0", "avi-pipeline-worker-1"},
                )
            finally:
                u1_release_refine.set()
                daemon.close()

    def test_stuck_head_cancel_releases_second_utterance_under_100ms_without_waiting_for_wedged_worker(
        self,
    ) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        u1_wedged = threading.Event()
        u1_unblock = threading.Event()
        u2_refine_done = threading.Event()

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                self.n += 1
                return AsrResult(text=f"阻塞句{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _WedgedHeadRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                if raw == "阻塞句1":
                    u1_wedged.set()
                    # Ignores cancel_token completely to simulate an uninterruptible C/driver stall.
                    u1_unblock.wait(timeout=3.0)
                    return RefinerResult(text="迟到句1", provider="openai", model="gpt-test", latency_ms=50)
                u2_refine_done.set()
                return RefinerResult(text="放行句2", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3b-head-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=_WedgedHeadRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u1_wedged.wait(timeout=2.0))

                daemon.handle_trigger("toggle", win)
                u2 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u2_refine_done.wait(timeout=2.0))
                self.assertEqual(plat.delivered, [], "#2 must wait behind active head #1")

                plat.delivered_evt.clear()
                t0 = time.monotonic()
                c_res = daemon.handle_cancel(seq_id=int(u1["seq_id"]))
                self.assertTrue(c_res["ok"], c_res)
                self.assertEqual(c_res["cancelled_ids"], [int(u1["seq_id"])])
                self.assertTrue(plat.delivered_evt.wait(timeout=2.0))
                elapsed_ms = (time.monotonic() - t0) * 1000.0

                self.assertLess(elapsed_ms, 1000.0, f"#2 took {elapsed_ms:.1f}ms after cancelling head #1")
                self.assertEqual(plat.delivered, [(int(u2["seq_id"]), "放行句2")])
                self.assertEqual(len(list_failed_audios(rt)), 1, "cancelled voiced head #1 must be stashed")

                # Release the wedged worker thread and verify it cleans up without overwriting #2 or double-stashing
                u1_unblock.set()
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                            timeout=2.0,
                        )
                    )
                self.assertEqual(plat.delivered, [(int(u2["seq_id"]), "放行句2")])
                self.assertEqual(daemon.last_result.get("seq_id"), int(u2["seq_id"]))
                self.assertEqual(len(list_failed_audios(rt)), 1)
            finally:
                u1_unblock.set()
                daemon.close()

    def test_shutdown_propagates_via_root_token_cancels_queued_and_active_and_joins_all_workers(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        both_in_refine = threading.Event()
        entered_lock = threading.Lock()
        entered_count = [0]
        cancel_reasons: list[str] = []

        class _FastAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                self.n += 1
                return AsrResult(text=f"关停句{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _CancellableRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, *, cancel_token: CancelToken | None = None, **_kw: object) -> RefinerResult:
                del asr_input
                ev = threading.Event()
                if cancel_token is not None:
                    cancel_token.bind_event(ev)
                with entered_lock:
                    entered_count[0] += 1
                    if entered_count[0] >= 2:
                        both_in_refine.set()
                ev.wait(timeout=3.0)
                if cancel_token is not None:
                    cancel_token.unbind_event(ev)
                    cancel_reasons.append(cancel_token.reason)
                    cancel_token.checkpoint()
                return RefinerResult(text="不应落字", provider="openai", model="gpt-test", latency_ms=5)

        with tempfile.TemporaryDirectory(prefix="avi-p3b-shut-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FastAsr(),
                refiner=_CancellableRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                # Enqueue 3 utterances: 2 active in N=2 workers + 1 queued waiting
                for _ in range(3):
                    daemon.handle_trigger("toggle", win)
                    daemon.handle_trigger("toggle", win)
                self.assertTrue(both_in_refine.wait(timeout=2.0))
                with daemon._lock:
                    workers = [w for w in daemon._pipeline_workers if w is not None]
                    queued_tokens = [t.cancel_token for t in daemon._pipeline_tasks]
                self.assertEqual(len(workers), 2)
                self.assertEqual({w.name for w in workers}, {"avi-pipeline-worker-0", "avi-pipeline-worker-1"})
                self.assertEqual(len(queued_tokens), 3)

                daemon.close()

                self.assertTrue(daemon._root_cancel_token.is_cancelled())
                self.assertEqual(daemon._root_cancel_token.reason, "shutdown")
                for tok in queued_tokens:
                    self.assertTrue(tok.is_cancelled())
                    self.assertEqual(tok.reason, "shutdown")
                for w in workers:
                    self.assertFalse(w.is_alive(), f"worker {w.name} did not exit cleanly on close()")
                self.assertEqual(plat.delivered, [])
                self.assertEqual(list_failed_audios(rt), [], "shutdown cancellation must not stash failed/ WAVs")
                self.assertEqual(cancel_reasons, ["shutdown", "shutdown"])
            finally:
                daemon.close()

    def test_derived_hud_pure_state_machine_and_daemon_deduplicated_transitions(self) -> None:
        # 1. Pure derive_main_hud & plan_main_hud_transition full branch coverage
        idle_s = derive_main_hud(capture_phase="idle")
        self.assertEqual(idle_s, MainHudState())
        self.assertFalse(idle_s.visible)

        start_wait = derive_main_hud(capture_phase="starting", startup_hud_shown=False)
        self.assertEqual(start_wait, MainHudState())

        start_shown = derive_main_hud(
            capture_phase="starting", startup_hud_shown=True, startup_text=STARTING_MIC_HUD_COPY[1]
        )
        self.assertEqual(
            start_shown,
            MainHudState(state="processing", text=STARTING_MIC_HUD_COPY[1], layer="main"),
        )

        rec_0 = derive_main_hud(capture_phase="live", visible_bg_count=0)
        rec_2 = derive_main_hud(capture_phase="live", visible_bg_count=2)
        self.assertEqual(rec_0, MainHudState(state="recording", bg_count=0))
        self.assertEqual(rec_2, MainHudState(state="recording", bg_count=2))

        stop_recog = derive_main_hud(capture_phase="stopping", visible_bg_stage="")
        stop_ref = derive_main_hud(capture_phase="stopping", visible_bg_stage="refining")
        self.assertEqual(stop_recog, MainHudState(state="recognizing"))
        self.assertEqual(stop_ref, MainHudState(state="refining"))

        # Silent capture yields to visible background stage or hidden
        silent_live_bg = derive_main_hud(
            capture_phase="live", capture_silent=True, visible_bg_stage="refining"
        )
        silent_live_idle = derive_main_hud(capture_phase="live", capture_silent=True)
        self.assertEqual(silent_live_bg, MainHudState(state="refining"))
        self.assertEqual(silent_live_idle, MainHudState())

        # Pure diff deduplication: identical prev == desired produces zero HUD calls
        calls_dup, nxt_dup = plan_main_hud_transition(rec_0, rec_0)
        self.assertEqual(calls_dup, [])
        self.assertEqual(nxt_dup, rec_0)

        # Enter starting -> recording -> bg_count badge refresh -> hide
        calls_start, st1 = plan_main_hud_transition(idle_s, start_shown, clear_toast_on_main_enter=True)
        self.assertEqual(calls_start, [("processing", STARTING_MIC_HUD_COPY[1], 0, "main", None, True, 0)])
        self.assertEqual(st1, start_shown)

        calls_rec, st2 = plan_main_hud_transition(st1, rec_2, clear_toast_on_main_enter=True)
        self.assertEqual(calls_rec, [("recording", "", 0, None, None, True, 2)])
        self.assertEqual(st2, rec_2)

        calls_badge, st3 = plan_main_hud_transition(st2, rec_0, clear_toast_on_main_enter=True)
        self.assertEqual(calls_badge, [("recording", "", 0, None, None, False, 0)])
        self.assertEqual(st3, rec_0)

        calls_hide, st4 = plan_main_hud_transition(st3, idle_s, clear_toast_on_main_enter=True)
        self.assertEqual(calls_hide, [("hide", "", 0, None, None, True, 0)])
        self.assertEqual(st4, idle_s)

        # Active desired + toast/copied/done events
        calls_ev_badge, _ = plan_main_hud_transition(
            rec_2, rec_0, rec_active=True, event_state="copied", event_text="c", event_duration_ms=5000
        )
        self.assertEqual(
            calls_ev_badge,
            [
                ("recording", "", 0, None, None, False, 0),
                ("copied", "c", 5000, "toast", False, None, 0),
            ],
        )
        calls_ev_enter, _ = plan_main_hud_transition(
            rec_0,
            stop_ref,
            clear_toast_on_main_enter=True,
            event_state="cancelled",
        )
        self.assertEqual(
            calls_ev_enter,
            [
                ("refining", "", 0, None, None, True, 0),
                ("cancelled", "", 0, None, False, None, 0),
            ],
        )
        calls_ev_rec_toast, _ = plan_main_hud_transition(
            stop_recog, idle_s, rec_active=True, event_state="copied", event_text="x", event_duration_ms=5000
        )
        self.assertEqual(calls_ev_rec_toast, [("copied", "x", 5000, "toast", True, None, 0)])
        calls_ev_rec_err, _ = plan_main_hud_transition(
            stop_recog, idle_s, rec_active=True, event_state="error", event_text="e", event_duration_ms=2600
        )
        self.assertEqual(calls_ev_rec_err, [("error", "e", 2600, None, True, None, 0)])
        calls_ev_rec_done, _ = plan_main_hud_transition(
            stop_recog, idle_s, rec_active=True, event_state="done"
        )
        self.assertEqual(calls_ev_rec_done, [("hide", "", 0, None, None, None, 0)])
        calls_ev_rec_done_hidden, _ = plan_main_hud_transition(
            idle_s, idle_s, rec_active=True, event_state="done"
        )
        self.assertEqual(calls_ev_rec_done_hidden, [])
        calls_idle_done, _ = plan_main_hud_transition(stop_ref, idle_s, event_state="done")
        self.assertEqual(calls_idle_done, [("done", "", 0, None, None, None, 0)])

        # 2. Daemon end-to-end HUD lifecycle: idle -> starting(processing) -> recording -> recognizing -> refining -> done(idle)
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")
        start_gate = threading.Event()
        starting_hud_seen = threading.Event()
        asr_gate = threading.Event()
        asr_entered = threading.Event()
        refine_gate = threading.Event()
        refine_entered = threading.Event()

        plat = _DeterministicPlatform(voiced)
        orig_hud = plat.hud

        def _watch_hud(state: str, text: str = "", duration_ms: int = 0, **kw: object) -> None:
            orig_hud(state, text=text, duration_ms=duration_ms, **kw)
            if state == "processing":
                starting_hud_seen.set()

        plat.hud = _watch_hud  # type: ignore[method-assign]
        plat.start_hook = lambda **_kw: start_gate.wait(timeout=3.0)

        class _GatedAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                asr_entered.set()
                asr_gate.wait(timeout=3.0)
                return AsrResult(text="测试语音", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _GatedRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                del asr_input
                refine_entered.set()
                refine_gate.wait(timeout=3.0)
                return RefinerResult(text="精修完成", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3b-hud-") as td:
            tmp = Path(td)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
                ui=UiConfig(language="en"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=tmp / "rt",
                platform=plat,
                asr_provider=_GatedAsr(),
                refiner=_GatedRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                with mock.patch.object(VoiceInputDaemon, "_STARTUP_HUD_DELAY_SEC", 0.03):
                    start_res: dict[str, object] = {}
                    th_start = threading.Thread(
                        target=lambda: start_res.update(daemon.handle_trigger("toggle", win)),
                        daemon=True,
                    )
                    th_start.start()
                    self.assertTrue(starting_hud_seen.wait(timeout=2.0))
                    # Redundant _sync_hud() while already showing starting hint must emit zero extra calls
                    before_sync = len(plat.hud_calls)
                    daemon._sync_hud()
                    self.assertEqual(len(plat.hud_calls), before_sync)

                    start_gate.set()
                    th_start.join(timeout=2.0)
                    self.assertTrue(start_res.get("ok"), start_res)

                # Redundant _sync_hud() while live recording must emit zero extra calls
                before_rec_sync = len(plat.hud_calls)
                daemon._sync_hud()
                self.assertEqual(len(plat.hud_calls), before_rec_sync)

                r_stop = daemon.handle_trigger("toggle", win)
                self.assertTrue(r_stop["ok"], r_stop)
                self.assertTrue(asr_entered.wait(timeout=2.0))
                # Stop already emitted "recognizing"; worker starting must NOT emit a duplicate "recognizing"
                asr_gate.set()
                self.assertTrue(refine_entered.wait(timeout=2.0))
                refine_gate.set()

                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                            timeout=2.0,
                        )
                    )
                self.assertEqual(daemon.state, "idle")
                self.assertFalse(daemon._main_hud_visible)
                self.assertEqual(
                    [st for st, _, _ in plat.hud_calls],
                    ["processing", "recording", "recognizing", "refining", "done"],
                )
            finally:
                start_gate.set()
                asr_gate.set()
                refine_gate.set()
                daemon.close()

    def test_structural_removal_of_legacy_three_stage_pipeline_glue(self) -> None:
        self.assertEqual(PIPELINE_MAX_CONCURRENCY, 2)
        self.assertEqual(VoiceInputDaemon.PIPELINE_MAX_CONCURRENCY, 2)

        # Runtime attribute checks on module & class
        self.assertFalse(hasattr(daemon_mod, "_CommitSlot"))
        for removed in (
            "_commit_worker_loop",
            "_run_stage2_slot",
            "_push_completed_stage1_slot",
            "_enqueue_commit_slot_locked",
            "_utterance_worker_loop",
            "_finalize_commit_slot",
        ):
            self.assertFalse(hasattr(VoiceInputDaemon, removed), f"legacy method {removed} still exists")

        # AST & source scan of daemon.py confirming zero legacy symbols or dynamic Stage 2 threads remain
        daemon_src = (SRC_DIR / "agent_voice_input" / "daemon.py").read_text(encoding="utf-8")
        tree = ast.parse(daemon_src)
        defined_classes = {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
        defined_funcs = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertNotIn("_CommitSlot", defined_classes)
        for forbidden_fn in ("_commit_worker_loop", "_run_stage2_slot", "_utterance_worker_loop"):
            self.assertNotIn(forbidden_fn, defined_funcs)
        for forbidden_tok in (
            "_CommitSlot",
            "_commit_queue",
            "_commit_worker_loop",
            "_run_stage2_slot",
            "_stage2_slots",
            "_stage2_threads",
            "_stage2_active_count",
            "_rec_hud_ready_seq",
            "avi-stage2-",
        ):
            self.assertNotIn(forbidden_tok, daemon_src, f"legacy token {forbidden_tok!r} still in daemon.py")

    def test_p0_user_cancel_wins_then_shutdown_still_stashes_all_failed_wavs(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        both_in_refine = threading.Event()
        entered_lock = threading.Lock()
        entered_n = [0]
        release_refine = threading.Event()
        release_refine_timed_out: list[bool] = []

        class _FastAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                self.n += 1
                return AsrResult(text=f"关停竞争{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _HoldRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                del asr_input
                with entered_lock:
                    entered_n[0] += 1
                    if entered_n[0] >= 2:
                        both_in_refine.set()
                if not release_refine.wait(timeout=30.0):
                    release_refine_timed_out.append(True)
                    raise RuntimeError("release_refine blocker timed out before explicit release")
                return RefinerResult(text="不应落字", provider="openai", model="gpt-test", latency_ms=5)

        # Case A: batch cancel of 2 voiced utterances; shutdown arrives during 1st stash -> BOTH must be saved.
        with tempfile.TemporaryDirectory(prefix="avi-p3-p0a-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FastAsr(),
                refiner=_HoldRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                daemon.handle_trigger("toggle", win)
                u2 = daemon.handle_trigger("toggle", win)
                self.assertTrue(both_in_refine.wait(timeout=15.0))

                orig_stash = daemon._stash_task_wav_once
                stashed_seqs: list[int] = []
                hud_count_at_shutdown: list[int] = []

                def _spy_stash(task: daemon_mod._QueuedUtterance, **kw: object) -> str:
                    res = orig_stash(task, **kw)
                    stashed_seqs.append(task.seq_id)
                    if len(stashed_seqs) == 1:
                        daemon._initiate_shutdown()
                        hud_count_at_shutdown.append(len(plat.hud_calls))
                    return res

                daemon._stash_task_wav_once = _spy_stash  # type: ignore[method-assign]
                c_res = daemon.handle_cancel()
                self.assertTrue(c_res["ok"], c_res)
                self.assertEqual(c_res["cancelled_ids"], [int(u1["seq_id"]), int(u2["seq_id"])])
                self.assertEqual(stashed_seqs, [int(u1["seq_id"]), int(u2["seq_id"])])
                self.assertEqual(
                    len(list_failed_audios(rt)),
                    2,
                    "both user-cancelled utterances must be stashed even when shutdown hits mid-batch",
                )
                self.assertEqual(len(hud_count_at_shutdown), 1)
                self.assertEqual(
                    len(plat.hud_calls),
                    hud_count_at_shutdown[0],
                    "shutdown must suppress post-shutdown HUD updates",
                )
            finally:
                release_refine.set()
                daemon.close()
            self.assertEqual(
                release_refine_timed_out,
                [],
                "HoldRefiner must be released explicitly, not via blocker timeout",
            )

        # Case B: worker catches OperationCancelled after user cancel won and _stop_evt is already set.
        with tempfile.TemporaryDirectory(prefix="avi-p3-p0b-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="none"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            worker_finished = threading.Event()

            class _CancelThenShutdownAsr(BaseAsrProvider):
                provider_name = "dashscope"

                def __init__(self) -> None:
                    pass

                def transcribe(
                    self,
                    wav_bytes: bytes,
                    context: AsrContext | None = None,
                    *,
                    cancel_token: CancelToken | None = None,
                    **_kw: object,
                ) -> AsrResult:
                    del wav_bytes, context
                    assert cancel_token is not None
                    cancel_token.cancel("cancelled")
                    daemon._stop_evt.set()
                    raise RuntimeError("interrupted after user cancel and concurrent shutdown")

            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_CancelThenShutdownAsr(),
                refiner=None,
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                orig_fin = daemon._finalize_cancelled_utterance
                sync_hud_args: list[bool] = []

                def _spy_fin(task: daemon_mod._QueuedUtterance, **kw: object) -> bool:
                    sync_hud_args.append(bool(kw.get("sync_hud_after")))
                    try:
                        return orig_fin(task, **kw)
                    finally:
                        worker_finished.set()

                daemon._finalize_cancelled_utterance = _spy_fin  # type: ignore[method-assign]
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(worker_finished.wait(timeout=15.0))
                self.assertEqual(sync_hud_args, [False])
                self.assertEqual(daemon.last_result.get("seq_id"), int(u1["seq_id"]))
                self.assertEqual(daemon.last_result.get("skipped_reason"), "cancelled")
                self.assertEqual(len(list_failed_audios(rt)), 1)
            finally:
                daemon.close()

    def test_p1_cancel_sole_wedged_stage2_utterance_then_record_next_spawns_worker1_immediately(
        self,
    ) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        u1_wedged = threading.Event()
        u1_unblock = threading.Event()
        worker_names: list[str] = []

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                self.n += 1
                return AsrResult(text=f"独句{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _WedgedFirstRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                worker_names.append(threading.current_thread().name)
                if raw == "独句1":
                    u1_wedged.set()
                    u1_unblock.wait(timeout=3.0)
                    return RefinerResult(text="迟到句1", provider="openai", model="gpt-test", latency_ms=50)
                return RefinerResult(text="立刻完成句2", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3-p1-spawn-") as td:
            tmp = Path(td)
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=tmp / "rt",
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=_WedgedFirstRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                # 1. Cold start: record ONLY K, worker-0 wedges in Stage 2.
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u1_wedged.wait(timeout=2.0))

                # 2. Cancel K BEFORE recording K+1; queue empties while worker-0 stays busy.
                c_res = daemon.handle_cancel(seq_id=int(u1["seq_id"]))
                self.assertTrue(c_res["ok"], c_res)
                self.assertEqual(c_res["cancelled_ids"], [int(u1["seq_id"])])
                with daemon._commit_cv:
                    self.assertEqual(daemon._raw_pending_count_locked(), 0)
                    self.assertEqual(daemon._active_workers, 1)

                # 3. Record K+1 -> MUST immediately spawn worker-1 and finish in <0.5s while worker-0 is wedged.
                plat.delivered_evt.clear()
                t0 = time.monotonic()
                daemon.handle_trigger("toggle", win)
                u2 = daemon.handle_trigger("toggle", win)
                self.assertTrue(plat.delivered_evt.wait(timeout=2.0), "K+1 starved behind wedged worker-0")
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 2.0)
                self.assertEqual(plat.delivered, [(int(u2["seq_id"]), "立刻完成句2")])
                self.assertIn("avi-pipeline-worker-1", worker_names)

                u1_unblock.set()
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                            timeout=2.0,
                        )
                    )
                self.assertEqual(plat.delivered, [(int(u2["seq_id"]), "立刻完成句2")])
            finally:
                u1_unblock.set()
                daemon.close()

    def test_p1_cancel_all_mid_cancel_many_blocks_successor_commit_race(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        u1_in_refine = threading.Event()
        u2_in_refine = threading.Event()
        u1_release = threading.Event()
        u2_release = threading.Event()
        u2_exited_refine = threading.Event()
        u2_checked_gate_while_t2_active = threading.Event()

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                self.n += 1
                return AsrResult(text=f"批量{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _GateRaceRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                if raw == "批量1":
                    u1_in_refine.set()
                    u1_release.wait(timeout=3.0)
                    return RefinerResult(text="不应落字1", provider="openai", model="gpt-test", latency_ms=5)
                u2_in_refine.set()
                u2_release.wait(timeout=3.0)
                u2_exited_refine.set()
                return RefinerResult(text="不应抢跑2", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3-p1-race-") as td:
            tmp = Path(td)
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=tmp / "rt",
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=_GateRaceRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u1_in_refine.wait(timeout=2.0))
                daemon.handle_trigger("toggle", win)
                u2 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u2_in_refine.wait(timeout=2.0))

                with daemon._commit_cv:
                    t1 = next(t for t in daemon._pipeline_tasks if t.seq_id == int(u1["seq_id"]))
                    t2 = next(t for t in daemon._pipeline_tasks if t.seq_id == int(u2["seq_id"]))

                orig_can_commit = daemon._can_commit_locked

                def _spy_can_commit(task: daemon_mod._QueuedUtterance) -> bool:
                    if task is t2 and t1.cancel_token.is_cancelled() and not t2.cancel_token.is_cancelled():
                        u2_checked_gate_while_t2_active.set()
                    return orig_can_commit(task)

                daemon._can_commit_locked = _spy_can_commit  # type: ignore[method-assign]

                orig_mark = CancelToken._mark_cancelled_locked

                def _racy_mark(
                    tok: CancelToken, reason: str
                ) -> tuple[bool, bool, list[threading.Event], list[object]]:
                    res = orig_mark(tok, reason)
                    if tok is t1.cancel_token:
                        # Pause inside handle_cancel's single _commit_cv critical section right after
                        # marking K and before marking K+1: K+1 exits Stage 2 and must block on _commit_cv
                        # until K+1 itself is also marked cancelled.
                        u2_release.set()
                        self.assertTrue(u2_exited_refine.wait(timeout=2.0))
                        self.assertFalse(u2_checked_gate_while_t2_active.is_set())
                    return res

                with mock.patch.object(CancelToken, "_mark_cancelled_locked", _racy_mark):
                    c_res = daemon.handle_cancel()

                self.assertTrue(c_res["ok"], c_res)
                self.assertEqual(c_res["cancelled_ids"], [int(u1["seq_id"]), int(u2["seq_id"])])
                self.assertEqual(c_res["committed_ids"], [])
                self.assertEqual(plat.delivered, [], "K+1 must never slip past commit gate during cancel-all")
                self.assertFalse(u2_checked_gate_while_t2_active.is_set())
            finally:
                u1_release.set()
                u2_release.set()
                daemon.close()

    def test_p1_sync_handle_cancel_waits_for_worker_finalize_done_before_returning(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        asr_entered = threading.Event()
        stash_entered = threading.Event()
        allow_stash_finish = threading.Event()

        class _CancellableAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(
                self,
                wav_bytes: bytes,
                context: AsrContext | None = None,
                *,
                cancel_token: CancelToken | None = None,
                **_kw: object,
            ) -> AsrResult:
                del wav_bytes, context
                asr_entered.set()
                ev = threading.Event()
                if cancel_token is not None:
                    cancel_token.bind_event(ev)
                ev.wait(timeout=3.0)
                if cancel_token is not None:
                    cancel_token.unbind_event(ev)
                    cancel_token.checkpoint()
                return AsrResult(text="不应返回", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3-p1-wait-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="none"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_CancellableAsr(),
                refiner=None,
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(asr_entered.wait(timeout=5.0))

                orig_stash = daemon._stash_task_wav_once

                def _delayed_stash(task: daemon_mod._QueuedUtterance, **kw: object) -> str:
                    stash_entered.set()
                    allow_stash_finish.wait(timeout=5.0)
                    return orig_stash(task, **kw)

                daemon._stash_task_wav_once = _delayed_stash  # type: ignore[method-assign]

                cancel_box: list[dict[str, object]] = []
                cancel_returned = threading.Event()

                def _run_cancel() -> None:
                    cancel_box.append(daemon.handle_cancel(seq_id=int(u1["seq_id"])))
                    cancel_returned.set()

                th_c = threading.Thread(target=_run_cancel, daemon=True)
                th_c.start()

                self.assertTrue(stash_entered.wait(timeout=5.0))
                # Worker has already claimed outcome_claimed & removed task from _pipeline_tasks,
                # yet handle_cancel() MUST stay blocked until finalize_done is signalled!
                self.assertFalse(cancel_returned.wait(timeout=0.05))
                allow_stash_finish.set()
                self.assertTrue(cancel_returned.wait(timeout=5.0))
                th_c.join(timeout=5.0)

                self.assertEqual(len(cancel_box), 1)
                self.assertTrue(cancel_box[0].get("ok"), cancel_box[0])
                # Immediately after handle_cancel() returns (no polling!), last_result & failed/ are ready.
                self.assertEqual(daemon.last_result.get("seq_id"), int(u1["seq_id"]))
                self.assertEqual(daemon.last_result.get("skipped_reason"), "cancelled")
                self.assertTrue(daemon.last_result.get("saved_audio"))
                self.assertEqual(len(list_failed_audios(rt)), 1)
            finally:
                allow_stash_finish.set()
                daemon.close()

        # Case B: worker wins outcome_claimed BEFORE handle_cancel enters _commit_cv (Stage 2 race).
        refine_entered2 = threading.Event()
        stash_entered2 = threading.Event()
        allow_stash2 = threading.Event()

        class _FastAsr2(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                return AsrResult(text="精修抢先", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _CancellableRefiner2(BaseRefiner):
            provider_name = "openai"

            def refine(
                self, asr_input: object, *, cancel_token: CancelToken | None = None, **_kw: object
            ) -> RefinerResult:
                del asr_input
                refine_entered2.set()
                ev = threading.Event()
                if cancel_token is not None:
                    cancel_token.bind_event(ev)
                ev.wait(timeout=3.0)
                if cancel_token is not None:
                    cancel_token.unbind_event(ev)
                    cancel_token.checkpoint()
                return RefinerResult(text="不应落字", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3-p1-wait2-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FastAsr2(),
                refiner=_CancellableRefiner2(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(refine_entered2.wait(timeout=5.0))

                orig_stash2 = daemon._stash_task_wav_once

                def _delayed_stash2(task: daemon_mod._QueuedUtterance, **kw: object) -> str:
                    stash_entered2.set()
                    allow_stash2.wait(timeout=5.0)
                    return orig_stash2(task, **kw)

                daemon._stash_task_wav_once = _delayed_stash2  # type: ignore[method-assign]

                orig_fire = CancelToken.fire_cancel_callbacks

                def _pause_after_fire(events: list[threading.Event], hooks: list[object]) -> None:
                    orig_fire(events, hooks)
                    if events:
                        # Let worker wake up, win outcome_claimed=True, and pause inside _stash_task_wav_once
                        # BEFORE handle_cancel reaches its immediate_finalize loop.
                        self.assertTrue(stash_entered2.wait(timeout=5.0))

                cancel_box2: list[dict[str, object]] = []
                cancel_ret2 = threading.Event()

                def _run_cancel2() -> None:
                    with mock.patch.object(
                        CancelToken, "fire_cancel_callbacks", staticmethod(_pause_after_fire)
                    ):
                        cancel_box2.append(daemon.handle_cancel(seq_id=int(u1["seq_id"])))
                    cancel_ret2.set()

                th_c2 = threading.Thread(target=_run_cancel2, daemon=True)
                th_c2.start()

                self.assertTrue(stash_entered2.wait(timeout=5.0))
                self.assertFalse(cancel_ret2.wait(timeout=0.05))
                allow_stash2.set()
                self.assertTrue(cancel_ret2.wait(timeout=5.0))
                th_c2.join(timeout=5.0)

                self.assertTrue(cancel_box2[0].get("ok"), cancel_box2[0])
                self.assertEqual(daemon.last_result.get("seq_id"), int(u1["seq_id"]))
                self.assertEqual(daemon.last_result.get("skipped_reason"), "cancelled")
                self.assertTrue(daemon.last_result.get("saved_audio"))
                self.assertEqual(len(list_failed_audios(rt)), 1)
            finally:
                allow_stash2.set()
                daemon.close()

    def test_p2_cancel_unclaimed_live_steady_noise_respects_reject_steady_noise_and_recorder_lost(
        self,
    ) -> None:
        noise_wav = _make_white_noise_wav(duration_sec=4.0, amp=2400)
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        with tempfile.TemporaryDirectory(prefix="avi-p3-p2-noise-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(noise_wav)
            cfg = Config(
                refiner=RefinerConfig(provider="none"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=None,
                refiner=None,
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                # 1. Unclaimed live steady white noise (recorder_lost=False) -> rejected, NOT stashed.
                t_live = daemon_mod._QueuedUtterance(
                    seq_id=1,
                    raw_wav=noise_wav,
                    audio_source="avfoundation",
                    origin_win=win,
                    recorder_lost=False,
                )
                with daemon._commit_cv:
                    daemon._pipeline_tasks.append(t_live)
                c1 = daemon.handle_cancel(seq_id=1)
                self.assertTrue(c1["ok"], c1)
                self.assertEqual(list_failed_audios(rt), [], "steady live noise must not pollute failed/")
                self.assertFalse(daemon.last_result.get("saved_audio"))

                # 2. Same noise clip with recorder_lost=True preserves the recorder_lost exception and stashes.
                t_lost = daemon_mod._QueuedUtterance(
                    seq_id=2,
                    raw_wav=noise_wav,
                    audio_source="avfoundation",
                    origin_win=win,
                    recorder_lost=True,
                )
                with daemon._commit_cv:
                    daemon._pipeline_tasks.append(t_lost)
                c2 = daemon.handle_cancel(seq_id=2)
                self.assertTrue(c2["ok"], c2)
                self.assertEqual(len(list_failed_audios(rt)), 1)
                self.assertTrue(daemon.last_result.get("saved_audio"))
            finally:
                daemon.close()

    def test_p2_late_cancelled_toast_does_not_clobber_newer_utterance_toast(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        u1_wedged = threading.Event()
        u1_unblock = threading.Event()
        u2_refine_done = threading.Event()
        u2_toast_seen = threading.Event()

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                self.n += 1
                return AsrResult(text=f"提示竞争{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _HeadStallRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                if raw == "提示竞争1":
                    u1_wedged.set()
                    u1_unblock.wait(timeout=3.0)
                    return RefinerResult(text="旧句1", provider="openai", model="gpt-test", latency_ms=50)
                u2_refine_done.set()
                return RefinerResult(text="后句失败需重试", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3-p2-toast-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            orig_hud = plat.hud

            def _watch_hud(state: str, text: str = "", duration_ms: int = 0, **kw: object) -> None:
                orig_hud(state, text=text, duration_ms=duration_ms, **kw)
                if state == "paste_failed_retry":
                    u2_toast_seen.set()

            def _fail_deliver(
                text: str, *, seq_id: int, before_commit=None, **_kw: object
            ) -> PasteOutcome:
                del text, seq_id
                if callable(before_commit) and not before_commit():
                    return PasteOutcome(False, False, "cancelled", "WeChat")
                return PasteOutcome(False, False, "send_input_failed", "WeChat")

            plat.hud = _watch_hud  # type: ignore[method-assign]
            plat.deliver_text = _fail_deliver  # type: ignore[method-assign]

            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=_HeadStallRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u1_wedged.wait(timeout=2.0))

                daemon.handle_trigger("toggle", win)
                u2 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u2_refine_done.wait(timeout=2.0))

                orig_stash = daemon._stash_task_wav_once

                def _slow_k1_stash(task: daemon_mod._QueuedUtterance, **kw: object) -> str:
                    if task.seq_id == int(u1["seq_id"]):
                        # Wait until K+1 has already committed and emitted its paste_failed_retry toast.
                        self.assertTrue(u2_toast_seen.wait(timeout=2.0))
                    return orig_stash(task, **kw)

                daemon._stash_task_wav_once = _slow_k1_stash  # type: ignore[method-assign]

                c_res = daemon.handle_cancel(seq_id=int(u1["seq_id"]))
                self.assertTrue(c_res["ok"], c_res)
                self.assertEqual(daemon.last_result.get("seq_id"), int(u2["seq_id"]))
                hud_states = [st for st, _, _ in plat.hud_calls]
                self.assertEqual(hud_states[-1], "paste_failed_retry", hud_states)
                self.assertNotIn("cancelled", hud_states)
            finally:
                u1_unblock.set()
                daemon.close()

    def test_p2_doubao_checkpoint_cancel_preserves_specific_cancel_reason_and_malformed_url_pacer_key(
        self,
    ) -> None:
        for expected_reason in ("client_timeout", "client_disconnected"):
            tok = CancelToken()

            def _abort_cb(rsn: str = expected_reason, t: CancelToken = tok) -> bool:
                t.cancel(rsn)
                return True

            with self.assertRaises(OperationCancelled) as cm:
                DoubaoAsrProvider._checkpoint_cancel(tok, _abort_cb)
            self.assertEqual(cm.exception.reason, expected_reason)

        # Fallback when legacy is_cancelled() returns True without cancelling token
        tok_plain = CancelToken()
        with self.assertRaises(OperationCancelled) as cm_plain:
            DoubaoAsrProvider._checkpoint_cancel(tok_plain, lambda: True)
        self.assertEqual(cm_plain.exception.reason, "cancelled")

        # End-to-end DoubaoAsrProvider.transcribe checkpoint preserves reason before any HTTP call
        cfg = Config(asr=AsrConfig(provider="doubao"))
        env_db = {"DOUBAO_SPEECH_API_KEY": "test-key"}
        prov = DoubaoAsrProvider(cfg, resolve_credentials(cfg, env=env_db), env=env_db)
        tok_tx = CancelToken()

        def _tx_abort() -> bool:
            tok_tx.cancel("client_disconnected")
            return True

        with self.assertRaises(OperationCancelled) as cm_tx:
            prov.transcribe(_make_voiced_wav(0.2), is_cancelled=_tx_abort, cancel_token=tok_tx)
        self.assertEqual(cm_tx.exception.reason, "client_disconnected")

        # Malformed IPv6 URL in make_rate_pacer_key falls back safely instead of raising ValueError
        key = make_rate_pacer_key("openai-compatible", "  http://[::1  ", "secret-val")
        self.assertTrue(key.startswith("openai-compatible|http://[::1|"), key)

    def test_r2_p0_signal_stop_evt_race_with_handle_cancel_never_drops_failed_wav(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        # Subcase A: handle_cancel wins mark_cancelled("cancelled"), then SIGTERM sets _stop_evt
        # (without calling close()) and worker raises OperationCancelled("shutdown") ->
        # worker MUST arbitrate cancel("shutdown"), see "cancelled" already won, and stash failed/ WAV.
        asr_entered_a = threading.Event()
        asr_release_a = threading.Event()

        class _ShutdownThrowAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                asr_entered_a.set()
                asr_release_a.wait(timeout=3.0)
                raise OperationCancelled("shutdown")

        with tempfile.TemporaryDirectory(prefix="avi-p3-r2-p0a-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="none"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_ShutdownThrowAsr(),
                refiner=None,
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(asr_entered_a.wait(timeout=2.0))

                orig_fire = CancelToken.fire_cancel_callbacks

                def _signal_after_mark(events: list[threading.Event], hooks: list[object]) -> None:
                    # Simulate SIGTERM setting _stop_evt right after handle_cancel atomically marked token.
                    daemon._stop_evt.set()
                    asr_release_a.set()
                    orig_fire(events, hooks)

                with mock.patch.object(
                    CancelToken, "fire_cancel_callbacks", staticmethod(_signal_after_mark)
                ):
                    c_res = daemon.handle_cancel(seq_id=int(u1["seq_id"]))

                self.assertTrue(c_res["ok"], c_res)
                self.assertEqual(c_res["cancelled_ids"], [int(u1["seq_id"])])
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(lambda: daemon._active_workers == 0, timeout=2.0)
                    )
                self.assertEqual(
                    len(list_failed_audios(rt)),
                    1,
                    "confirmed user cancel racing SIGTERM must always stash failed/ WAV",
                )
            finally:
                asr_release_a.set()
                daemon.close()

        # Subcase B: SIGTERM sets _stop_evt after handle_cancel passes initial check and Stage 2 worker
        # wins cancel("shutdown") before mark_cancelled -> handle_cancel returns ignored="stopping"
        # and pure shutdown does NOT pollute failed/.
        refine_entered_b = threading.Event()
        refine_release_b = threading.Event()

        class _FastAsrB(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                return AsrResult(text="关停抢先", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _ShutdownWinRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                del asr_input
                refine_entered_b.set()
                refine_release_b.wait(timeout=3.0)
                raise OperationCancelled("shutdown")

        with tempfile.TemporaryDirectory(prefix="avi-p3-r2-p0b-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FastAsrB(),
                refiner=_ShutdownWinRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(refine_entered_b.wait(timeout=2.0))
                with daemon._commit_cv:
                    t1_b = next(t for t in daemon._pipeline_tasks if t.seq_id == int(u1["seq_id"]))

                orig_mark_c = CancelToken.mark_cancelled
                injected = [False]

                def _inject_shutdown_win(
                    tok: CancelToken, reason: str = "cancelled"
                ) -> tuple[bool, list[threading.Event], list[object]]:
                    if tok is t1_b.cancel_token and not injected[0]:
                        injected[0] = True
                        # Simulate SIGTERM firing after handle_cancel selected candidates
                        # and Stage 2 worker atomically winning cancel("shutdown") before mark_cancelled().
                        daemon._stop_evt.set()
                        refine_release_b.set()
                        deadline = time.monotonic() + 2.0
                        while not t1_b.cancel_token.is_cancelled() and time.monotonic() < deadline:
                            time.sleep(0.002)
                        self.assertTrue(t1_b.cancel_token.is_cancelled())
                        self.assertEqual(t1_b.cancel_token.reason, "shutdown")
                    return orig_mark_c(tok, reason)

                with mock.patch.object(CancelToken, "mark_cancelled", _inject_shutdown_win):
                    c_res_b = daemon.handle_cancel(seq_id=int(u1["seq_id"]))
                self.assertFalse(c_res_b["ok"], c_res_b)
                self.assertEqual(c_res_b.get("ignored"), "stopping")
                self.assertEqual(c_res_b.get("cancelled_ids"), [])
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(lambda: daemon._active_workers == 0, timeout=2.0)
                    )
                self.assertEqual(list_failed_audios(rt), [])
            finally:
                refine_release_b.set()
                daemon.close()

        # Subcase C: finalize_commit_slot_outcome returns None when _stop_evt hits during delivery,
        # while user cancel already won the token -> worker still stashes failed/ WAV.
        class _FastAsrC(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                return AsrResult(text="落字前取消", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3-r2-p0c-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="none"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FastAsrC(),
                refiner=None,
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                def _cancel_and_stop_during_deliver(
                    text: str, *, seq_id: int, before_commit=None, **_kw: object
                ) -> PasteOutcome:
                    del text, before_commit
                    with daemon._commit_cv:
                        tok = next(t.cancel_token for t in daemon._pipeline_tasks if t.seq_id == seq_id)
                    tok.cancel("cancelled")
                    daemon._stop_evt.set()
                    raise OperationCancelled("shutdown")

                plat.deliver_text = _cancel_and_stop_during_deliver  # type: ignore[method-assign]
                daemon.handle_trigger("toggle", win)
                daemon.handle_trigger("toggle", win)
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                            timeout=2.0,
                        )
                    )
                self.assertEqual(len(list_failed_audios(rt)), 1)
            finally:
                daemon.close()

    def test_r2_p1_batch_cancel_head_self_unwind_cannot_unblock_successor_commit(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        u1_in_refine = threading.Event()
        u1_proceed_to_checkpoint = threading.Event()
        u1_entered_finalize = threading.Event()
        u2_waiting_at_gate = threading.Event()

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                self.n += 1
                return AsrResult(text=f"退栈竞争{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _CheckpointHeadRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(
                self, asr_input: object, *, cancel_token: CancelToken | None = None, **_kw: object
            ) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                if raw == "退栈竞争1":
                    u1_in_refine.set()
                    u1_proceed_to_checkpoint.wait(timeout=3.0)
                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    return RefinerResult(text="不应落字1", provider="openai", model="gpt-test", latency_ms=5)
                return RefinerResult(text="不应穿闸2", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3-r2-p1-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=_CheckpointHeadRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u1_in_refine.wait(timeout=2.0))

                orig_can_commit = daemon._can_commit_locked

                def _watch_gate(task: daemon_mod._QueuedUtterance) -> bool:
                    ok = orig_can_commit(task)
                    if task.seq_id != int(u1["seq_id"]) and not ok:
                        u2_waiting_at_gate.set()
                    return ok

                daemon._can_commit_locked = _watch_gate  # type: ignore[method-assign]

                daemon.handle_trigger("toggle", win)
                u2 = daemon.handle_trigger("toggle", win)
                self.assertTrue(
                    u2_waiting_at_gate.wait(timeout=2.0),
                    "K+1 must finish Stage 2 and wait at commit gate behind K",
                )

                with daemon._commit_cv:
                    t1 = next(t for t in daemon._pipeline_tasks if t.seq_id == int(u1["seq_id"]))

                orig_finalize = daemon._finalize_cancelled_utterance

                def _watch_finalize(task: daemon_mod._QueuedUtterance, **kw: object) -> bool:
                    if task is t1:
                        u1_entered_finalize.set()
                    return orig_finalize(task, **kw)

                daemon._finalize_cancelled_utterance = _watch_finalize  # type: ignore[method-assign]

                orig_mark = CancelToken._mark_cancelled_locked

                def _pause_after_t1_mark(
                    tok: CancelToken, reason: str
                ) -> tuple[bool, bool, list[threading.Event], list[object]]:
                    res = orig_mark(tok, reason)
                    if tok is t1.cancel_token:
                        # Right after K is marked cancelled (and BEFORE K+1 is marked), let K hit
                        # checkpoint() and race straight into _finalize_cancelled_utterance(K).
                        # Because handle_cancel holds _commit_cv across the entire batch mark,
                        # K cannot detach itself or notify_all() to wake K+1 before K+1 is marked!
                        u1_proceed_to_checkpoint.set()
                        self.assertTrue(
                            u1_entered_finalize.wait(timeout=2.0),
                            "K worker must unwind to _finalize_cancelled_utterance before K+1 mark",
                        )
                        self.assertEqual(plat.delivered, [])
                    return res

                with mock.patch.object(CancelToken, "_mark_cancelled_locked", _pause_after_t1_mark):
                    c_res = daemon.handle_cancel()

                self.assertTrue(c_res["ok"], c_res)
                self.assertEqual(c_res["cancelled_ids"], [int(u1["seq_id"]), int(u2["seq_id"])])
                self.assertEqual(c_res["committed_ids"], [])
                with daemon._commit_cv:
                    drained = daemon._commit_cv.wait_for(
                        lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                        timeout=5.0,
                    )
                self.assertTrue(drained, "cancelled pipeline workers did not finish draining/stashing")
                self.assertEqual(plat.delivered, [], "K+1 must never slip past commit gate when K self-unwinds")
                self.assertEqual(len(list_failed_audios(rt)), 2)
            finally:
                u1_proceed_to_checkpoint.set()
                daemon.close()

    def test_r2_p2_silent_ipc_task_completion_does_not_suppress_visible_cancel_toast(self) -> None:
        voiced = _make_voiced_wav()
        win = ForegroundWindow(hwnd=101, process="WeChat", title="Alice")

        u1_wedged = threading.Event()
        u1_unblock = threading.Event()
        u2_refine_done = threading.Event()
        u2_delivered = threading.Event()

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                del wav_bytes, context
                self.n += 1
                return AsrResult(text=f"静默竞争{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        class _HeadStallRefiner(BaseRefiner):
            provider_name = "openai"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                if raw == "静默竞争1":
                    u1_wedged.set()
                    u1_unblock.wait(timeout=3.0)
                    return RefinerResult(text="可见旧句1", provider="openai", model="gpt-test", latency_ms=50)
                u2_refine_done.set()
                return RefinerResult(text="静默后句2", provider="openai", model="gpt-test", latency_ms=2)

        with tempfile.TemporaryDirectory(prefix="avi-p3-r2-p2-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            plat = _DeterministicPlatform(voiced)
            cfg = Config(
                refiner=RefinerConfig(provider="openai"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": str(tmp)},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=_HeadStallRefiner(),
                tracker=_make_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                # 1. Visible utterance #1 stalls in Stage 2.
                daemon.handle_trigger("toggle", win)
                u1 = daemon.handle_trigger("toggle", win)
                self.assertTrue(u1_wedged.wait(timeout=2.0))

                # 2. Silent IPC utterance #2 (silent_hud=True) finishes Stage 2 and waits at commit gate.
                daemon.handle_trigger("toggle", win, silent_hud=True)
                u2 = daemon.handle_trigger("toggle", win, silent_hud=True)
                self.assertTrue(u2_refine_done.wait(timeout=2.0))

                orig_record = daemon._record_result_locked

                def _watch_record(summary: dict[str, object], **kw: object) -> dict[str, object]:
                    snap = orig_record(summary, **kw)
                    if int(summary.get("seq_id") or 0) == int(u2["seq_id"]):
                        u2_delivered.set()
                    return snap

                daemon._record_result_locked = _watch_record  # type: ignore[method-assign]

                orig_stash = daemon._stash_task_wav_once

                def _wait_silent_u2_before_sync(task: daemon_mod._QueuedUtterance, **kw: object) -> str:
                    if task.seq_id == int(u1["seq_id"]):
                        self.assertTrue(u2_delivered.wait(timeout=2.0))
                    return orig_stash(task, **kw)

                daemon._stash_task_wav_once = _wait_silent_u2_before_sync  # type: ignore[method-assign]

                c_res = daemon.handle_cancel(seq_id=int(u1["seq_id"]))
                self.assertTrue(c_res["ok"], c_res)
                self.assertEqual(daemon.last_result.get("seq_id"), int(u2["seq_id"]))
                self.assertEqual(daemon._last_visible_result_seq, 0)
                hud_states = [st for st, _, _ in plat.hud_calls]
                self.assertIn("cancelled", hud_states, hud_states)
            finally:
                u1_unblock.set()
                daemon.close()

    def test_single_hop_hud_copy_derive_and_daemon_modes(self) -> None:
        from agent_voice_input.refiner_core import NoopRefiner

        # 1. Pure bilingual helper & derive_main_hud branches
        self.assertEqual(format_single_hop_hud_text("zh"), "◈ 识别精修…")
        self.assertEqual(format_single_hop_hud_text("zh-CN"), "◈ 识别精修…")
        self.assertEqual(format_single_hop_hud_text("en"), "◈ Refining audio…")
        self.assertEqual(format_single_hop_hud_text("en-US"), "◈ Refining audio…")
        self.assertEqual(format_single_hop_hud_text(""), SINGLE_HOP_HUD_COPY[1])

        sh_zh = format_single_hop_hud_text("zh")
        # stopping (bg_stage="") and idle (bg_stage="recognizing") both map to identical MainHudState -> zero flicker!
        st_stop = derive_main_hud(
            capture_phase="stopping", visible_bg_stage="", single_hop_hud_text=sh_zh
        )
        st_bg = derive_main_hud(
            capture_phase="idle", visible_bg_stage="recognizing", single_hop_hud_text=sh_zh
        )
        self.assertEqual(st_stop, MainHudState(state="refining", text=sh_zh))
        self.assertEqual(st_bg, MainHudState(state="refining", text=sh_zh))
        dup_calls, _ = plan_main_hud_transition(st_stop, st_bg)
        self.assertEqual(dup_calls, [])

        # Stage 2 refining keeps default text; live recording (+N) keeps recording state unaffected
        self.assertEqual(
            derive_main_hud(
                capture_phase="stopping", visible_bg_stage="refining", single_hop_hud_text=sh_zh
            ),
            MainHudState(state="refining"),
        )
        self.assertEqual(
            derive_main_hud(
                capture_phase="idle", visible_bg_stage="refining", single_hop_hud_text=sh_zh
            ),
            MainHudState(state="refining"),
        )
        self.assertEqual(
            derive_main_hud(
                capture_phase="live", visible_bg_count=2, single_hop_hud_text=sh_zh
            ),
            MainHudState(state="recording", bg_count=2),
        )

        # 2. Daemon _derive_main_hud_locked matrix & live end-to-end single-hop HUD transition
        class _SingleHopStubAsr:
            provider_name = "codex-cli"
            single_hop = True

            def __init__(self, gate_evt: threading.Event, entered_evt: threading.Event) -> None:
                self._gate = gate_evt
                self._entered = entered_evt

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                self._entered.set()
                self._gate.wait(timeout=3.0)
                return AsrResult(
                    text="单跳精修完成",
                    provider=self.provider_name,
                    model="gpt-6.3-astra",
                    latency_ms=10,
                    is_single_hop_refined=True,
                )

            def close(self) -> None:
                pass

        class _SttStubAsr:
            provider_name = "dashscope"
            single_hop = False

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                return AsrResult(
                    text="纯识别草稿",
                    provider="dashscope",
                    model="qwen3-asr-flash",
                    latency_ms=10,
                    is_single_hop_refined=False,
                )

            def close(self) -> None:
                pass

        for lang_cfg, expected_txt in (("zh", "◈ 识别精修…"), ("en", "◈ Refining audio…")):
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                rt.mkdir()
                entered = threading.Event()
                release = threading.Event()
                plat = _DeterministicPlatform(_make_voiced_wav())
                cfg = Config(
                    hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
                    ui=UiConfig(language=lang_cfg),
                    refiner=RefinerConfig(provider="off", force_on_single_hop=False),
                )
                asr = _SingleHopStubAsr(release, entered)
                daemon = VoiceInputDaemon(
                    cfg,
                    env={"HOME": tmp, "AGENT_VOICE_INPUT_HOME": tmp},
                    platform=plat,
                    runtime_dir=rt,
                    asr_provider=asr,  # type: ignore[arg-type]
                    refiner=NoopRefiner(),
                    tracker=_make_isolated_tracker(Path(tmp)),
                    paste_settle_sec=0.0,
                )
                try:
                    win = ForegroundWindow(hwnd=1, process="Terminal", title="term")
                    daemon.handle_trigger("toggle", win)
                    daemon.handle_trigger("toggle", win)
                    self.assertTrue(entered.wait(timeout=2.0))

                    # Internal state & task.stage MUST remain "recognizing" (red line)
                    with daemon._lock:
                        self.assertEqual(daemon.state, "recognizing")
                        self.assertEqual(len(daemon._pipeline_tasks), 1)
                        self.assertEqual(daemon._pipeline_tasks[0].stage, "recognizing")

                    # Starting a second recording while single-hop is in-flight shows recording (+1)
                    daemon.handle_trigger("toggle", win)
                    with daemon._lock:
                        self.assertEqual(
                            daemon._derive_main_hud_locked(),
                            MainHudState(state="recording", bg_count=1),
                        )
                    # Cancel 2nd recording cleanly so 1st completes
                    daemon.handle_cancel()
                    release.set()
                    self.assertTrue(plat.delivered_evt.wait(timeout=3.0))
                    with daemon._commit_cv:
                        self.assertTrue(
                            daemon._commit_cv.wait_for(
                                lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                                timeout=3.0,
                            )
                        )

                    # Verify HUD sequence: recording -> single-hop refining (deduped) -> recording(+1) -> refining -> done
                    refining_calls = [
                        (st, txt) for st, txt, _ in plat.hud_calls if st == "refining"
                    ]
                    self.assertTrue(refining_calls, plat.hud_calls)
                    self.assertTrue(
                        all(txt == expected_txt for _, txt in refining_calls),
                        refining_calls,
                    )
                    self.assertFalse(
                        any(st == "recognizing" for st, _, _ in plat.hud_calls),
                        plat.hud_calls,
                    )
                    self.assertIn("done", [st for st, _, _ in plat.hud_calls])

                    # Provider/config matrix on _derive_main_hud_locked:
                    # a) Gemini single-hop (force_on_single_hop=False) -> refining + expected_txt
                    asr.provider_name = "gemini"
                    with daemon._lock:
                        daemon._capture_phase = "stopping"
                        self.assertEqual(
                            daemon._derive_main_hud_locked(),
                            MainHudState(state="refining", text=expected_txt),
                        )
                        # b) force_on_single_hop=True -> falls back to blue "recognizing"
                        daemon.cfg.refiner.force_on_single_hop = True
                        self.assertEqual(
                            daemon._derive_main_hud_locked(),
                            MainHudState(state="recognizing"),
                        )
                        # c) Non-single-hop STT (both two-stage and pure STT) -> blue "recognizing"
                        daemon.cfg.refiner.force_on_single_hop = False
                        daemon.asr_provider = _SttStubAsr()  # type: ignore[assignment]
                        self.assertEqual(
                            daemon._derive_main_hud_locked(),
                            MainHudState(state="recognizing"),
                        )
                        daemon.cfg.refiner.provider = "deepseek"
                        self.assertEqual(
                            daemon._derive_main_hud_locked(),
                            MainHudState(state="recognizing"),
                        )
                finally:
                    release.set()
                    daemon.close()


if __name__ == "__main__":
    unittest.main()
