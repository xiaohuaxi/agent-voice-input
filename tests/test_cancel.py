"""Unit tests for the zero-dependency cancel.py core primitives."""
from __future__ import annotations

import contextvars
import math
import threading
import time
import unittest

from agent_voice_input import asr_providers, cancel, http_retry, http_transport
from agent_voice_input.cancel import (
    CancelToken,
    OperationCancelled,
    combine_cancel_check,
    deadline_after,
    remaining,
    sleep_cooperative,
    spawn_cancellable,
    step_timeout,
    wait_event,
)


class TestOperationCancelledAndReexports(unittest.TestCase):
    def test_operation_cancelled_is_base_exception_and_carries_reason(self) -> None:
        self.assertTrue(issubclass(OperationCancelled, BaseException))
        self.assertFalse(issubclass(OperationCancelled, Exception))

        default_exc = OperationCancelled()
        self.assertEqual(default_exc.reason, "")
        self.assertEqual(str(default_exc), "")

        shutdown_exc = OperationCancelled("shutdown")
        self.assertEqual(shutdown_exc.reason, "shutdown")
        self.assertEqual(str(shutdown_exc), "shutdown")

        # Must bypass broad ``except Exception:`` handlers.
        caught_as_exception = False
        caught_as_cancelled = False
        try:
            try:
                raise OperationCancelled("user_stop")
            except Exception:
                caught_as_exception = True
        except OperationCancelled as exc:
            caught_as_cancelled = True
            self.assertEqual(exc.reason, "user_stop")
        self.assertFalse(caught_as_exception)
        self.assertTrue(caught_as_cancelled)

    def test_backwards_compatible_reexports(self) -> None:
        self.assertIs(http_transport.CancelToken, cancel.CancelToken)
        self.assertIs(http_retry.CancelToken, cancel.CancelToken)
        self.assertIs(http_retry.combine_cancel_check, cancel.combine_cancel_check)
        self.assertIs(http_retry.sleep_cooperative, cancel.sleep_cooperative)
        self.assertIs(asr_providers.CancelToken, cancel.CancelToken)

    def test_combine_cancel_check_all_branches(self) -> None:
        flag = [False]
        fn = lambda: flag[0]  # noqa: E731
        tok = CancelToken()

        self.assertIsNone(combine_cancel_check(None, None))
        self.assertIs(combine_cancel_check(fn, None), fn)
        only_tok = combine_cancel_check(None, tok)
        assert only_tok is not None
        self.assertFalse(only_tok())

        both = combine_cancel_check(fn, tok)
        assert both is not None
        self.assertFalse(both())
        flag[0] = True
        self.assertTrue(both())
        flag[0] = False
        self.assertFalse(both())
        tok.cancel("stop")
        self.assertTrue(only_tok())
        self.assertTrue(both())


class TestCancelTokenStateMachine(unittest.TestCase):
    def test_active_to_cancelled_and_checkpoint(self) -> None:
        tok = CancelToken()
        self.assertEqual(tok.state, CancelToken.ACTIVE)
        self.assertEqual(tok.reason, "")
        self.assertFalse(tok.is_cancelled())
        self.assertFalse(tok.is_committed())
        tok.checkpoint()  # no-op while ACTIVE

        self.assertTrue(tok.cancel(""))
        self.assertEqual(tok.state, CancelToken.CANCELLED)
        self.assertEqual(tok.reason, "cancelled")
        self.assertTrue(tok.is_cancelled())
        self.assertFalse(tok.is_committed())

        # Second cancel and try_commit both return False; original reason preserved.
        self.assertFalse(tok.cancel("second_reason"))
        self.assertEqual(tok.reason, "cancelled")
        self.assertFalse(tok.try_commit())
        self.assertTrue(tok.is_cancelled())

        with self.assertRaises(OperationCancelled) as cm:
            tok.checkpoint()
        self.assertEqual(cm.exception.reason, "cancelled")

    def test_active_to_committed_is_irreversible(self) -> None:
        tok = CancelToken()
        fired: list[str] = []
        ev = threading.Event()
        tok.register_abort(lambda: fired.append("hook"))
        tok.bind_event(ev)

        self.assertTrue(tok.try_commit())
        self.assertTrue(tok.try_commit())  # idempotent
        self.assertEqual(tok.state, CancelToken.COMMITTED)
        self.assertTrue(tok.is_committed())
        self.assertFalse(tok.is_cancelled())
        self.assertFalse(tok.cancel("too_late"))
        tok.checkpoint()  # committed token never raises
        self.assertEqual(fired, [])
        self.assertFalse(ev.is_set())

        # Registering hooks/events on a committed token is a no-op.
        self.assertEqual(tok.register_abort(lambda: fired.append("late")), 0)
        tok.bind_event(ev)
        self.assertEqual(fired, [])
        self.assertFalse(ev.is_set())

    def test_cancel_many_marks_all_before_firing_hooks_and_events(self) -> None:
        t1 = CancelToken()
        t2 = CancelToken()
        t3 = CancelToken()
        t4 = CancelToken()
        t3.try_commit()
        t4.cancel("already")

        observed_states: list[tuple[bool, bool]] = []
        ev1 = threading.Event()

        class _BadEvent:
            def set(self) -> None:
                raise RuntimeError("bad event")

        t1.bind_event(ev1)
        t1.bind_event(_BadEvent())  # type: ignore[arg-type]

        def _hook_ok() -> None:
            observed_states.append((t1.is_cancelled(), t2.is_cancelled()))

        def _hook_boom() -> None:
            raise RuntimeError("hook failure must be swallowed")

        t1.register_abort(_hook_boom)
        t1.register_abort(_hook_ok)
        t2.register_abort(_hook_ok)

        cancelled, committed = CancelToken.cancel_many([t1, t2, t3, t4], "batch_stop")
        self.assertEqual(cancelled, [t1, t2])
        self.assertEqual(committed, [t3])
        self.assertEqual(t1.reason, "batch_stop")
        self.assertEqual(t2.reason, "batch_stop")
        self.assertEqual(t4.reason, "already")
        self.assertTrue(ev1.is_set())
        self.assertEqual(observed_states, [(True, True), (True, True)])

    def test_register_unregister_and_on_cancel_context_manager(self) -> None:
        tok = CancelToken()
        calls: list[str] = []

        # Unregistering id 0 is safe no-op.
        tok.unregister_abort(0)

        with tok.on_cancel(lambda: calls.append("normal_exit")):
            pass
        self.assertEqual(calls, [])

        with self.assertRaises(ValueError):
            with tok.on_cancel(lambda: calls.append("exc_exit")):
                raise ValueError("boom")
        self.assertEqual(calls, [])

        # Hook active when cancelled fires immediately.
        with tok.on_cancel(lambda: calls.append("fired")):
            tok.cancel("stop_now")
        self.assertEqual(calls, ["fired"])

        # Registering on already-cancelled token fires immediately and exits cleanly.
        with tok.on_cancel(lambda: calls.append("late_fire")):
            pass
        self.assertEqual(calls, ["fired", "late_fire"])

        # Exception inside immediate-fire hook is swallowed.
        def _bad() -> None:
            raise RuntimeError("immediate boom")

        with tok.on_cancel(_bad):
            pass

        # bind_event on already-cancelled token sets immediately; unbind_event removes before cancel.
        ev_pre = threading.Event()
        tok.bind_event(ev_pre)
        self.assertTrue(ev_pre.is_set())

        tok2 = CancelToken()
        ev_unbound = threading.Event()
        tok2.bind_event(ev_unbound)
        tok2.unbind_event(ev_unbound)
        tok2.cancel("gone")
        self.assertFalse(ev_unbound.is_set())

    def test_child_token_one_way_linkage_and_cleanup(self) -> None:
        # 1. Parent already cancelled -> child immediately cancelled with parent reason.
        p_dead = CancelToken()
        p_dead.cancel("shutdown")
        with p_dead.child() as c_dead:
            self.assertTrue(c_dead.is_cancelled())
            self.assertEqual(c_dead.reason, "shutdown")
            with self.assertRaises(OperationCancelled) as cm:
                c_dead.checkpoint()
            self.assertEqual(cm.exception.reason, "shutdown")

        # 2. Parent cancelled mid-block -> cascades to child & grandchild.
        root = CancelToken()
        leaf_fired: list[str] = []
        with root.child() as mid:
            with mid.child() as leaf:
                with leaf.on_cancel(lambda: leaf_fired.append(leaf.reason)):
                    root.cancel("parent_stop")
                self.assertTrue(mid.is_cancelled())
                self.assertEqual(mid.reason, "parent_stop")
                self.assertTrue(leaf.is_cancelled())
                self.assertEqual(leaf.reason, "parent_stop")
        self.assertEqual(leaf_fired, ["parent_stop"])

        # 3. Child cancel does NOT pollute parent; exiting block unlinks from long-lived parent.
        long_lived = CancelToken()
        for _ in range(5):
            with long_lived.child() as c:
                self.assertFalse(c.is_cancelled())
                self.assertTrue(c.cancel("sibling_failed"))
                self.assertFalse(long_lived.is_cancelled())
                self.assertEqual(long_lived.reason, "")
        self.assertEqual(len(long_lived._hooks), 0)

        # 4. Child commit does NOT pollute parent; later parent cancel does not cancel committed child.
        with long_lived.child() as c_commit:
            self.assertTrue(c_commit.try_commit())
            self.assertFalse(long_lived.is_committed())
            self.assertTrue(long_lived.cancel("shutdown"))
            self.assertTrue(c_commit.is_committed())
            self.assertFalse(c_commit.is_cancelled())

        # 5. Child of committed parent stays ACTIVE and clean.
        p_comm = CancelToken()
        p_comm.try_commit()
        with p_comm.child() as c_of_comm:
            self.assertFalse(c_of_comm.is_cancelled())
            self.assertFalse(c_of_comm.is_committed())


class TestCooperativeWaitAndDeadlines(unittest.TestCase):
    def test_sleep_cooperative_paths(self) -> None:
        slept: list[float] = []
        # Non-positive duration returns immediately.
        sleep_cooperative(0.0, sleep_fn=slept.append)
        sleep_cooperative(-1.0, sleep_fn=slept.append)
        self.assertEqual(slept, [])

        # Pre-cancelled via token or callback returns immediately.
        pre_tok = CancelToken()
        pre_tok.cancel("stop")
        sleep_cooperative(2.0, pre_tok, sleep_fn=slept.append)
        sleep_cooperative(2.0, sleep_fn=slept.append, is_cancelled=lambda: True)
        self.assertEqual(slept, [])

        # Custom sleep_fn delegates directly.
        sleep_cooperative(0.5, sleep_fn=slept.append)
        self.assertEqual(slept, [0.5])

        # Real time.sleep + cancel_token without is_cancelled wakes immediately on cancel.
        tok1 = CancelToken()
        th1 = threading.Timer(0.03, tok1.cancel, args=("wake",))
        th1.start()
        t0 = time.monotonic()
        try:
            sleep_cooperative(5.0, tok1)
        finally:
            th1.cancel()
            th1.join(timeout=1.0)
        self.assertLess(time.monotonic() - t0, 1.0)

        # Real time.sleep + cancel_token + is_cancelled wakes via is_cancelled and via cancel_token.
        tok2 = CancelToken()
        flag = [False]
        th2 = threading.Timer(0.02, lambda: flag.__setitem__(0, True))
        th2.start()
        t1 = time.monotonic()
        try:
            sleep_cooperative(5.0, tok2, is_cancelled=lambda: flag[0])
        finally:
            th2.cancel()
            th2.join(timeout=1.0)
        self.assertLess(time.monotonic() - t1, 1.0)

        # Real time.sleep + cancel_token + is_cancelled completes naturally when short.
        tok3 = CancelToken()
        sleep_cooperative(0.015, tok3, is_cancelled=lambda: False)

        # Real time.sleep + cancel_token + is_cancelled wakes via token event mid-slice.
        tok4 = CancelToken()
        th4 = threading.Timer(0.015, tok4.cancel, args=("ev_wake",))
        th4.start()
        t4 = time.monotonic()
        try:
            sleep_cooperative(5.0, tok4, is_cancelled=lambda: False)
        finally:
            th4.cancel()
            th4.join(timeout=1.0)
        self.assertLess(time.monotonic() - t4, 1.0)

        # Real time.sleep + is_cancelled only (seconds > 0.1) slices and exits early.
        flag2 = [False]
        th5 = threading.Timer(0.02, lambda: flag2.__setitem__(0, True))
        th5.start()
        t5 = time.monotonic()
        try:
            sleep_cooperative(2.0, is_cancelled=lambda: flag2[0])
        finally:
            th5.cancel()
            th5.join(timeout=1.0)
        self.assertLess(time.monotonic() - t5, 1.0)

        # Real time.sleep + is_cancelled only completes naturally when > 0.1s elapses.
        sleep_cooperative(0.11, is_cancelled=lambda: False)

    def test_wait_event_never_mutates_shared_event_on_cancel(self) -> None:
        shared_ev = threading.Event()
        tok = CancelToken()

        # Pre-cancelled: returns False or raises without mutating shared_ev.
        pre = CancelToken()
        pre.cancel("pre")
        self.assertFalse(wait_event(shared_ev, 1.0, pre))
        self.assertFalse(shared_ev.is_set())
        with self.assertRaises(OperationCancelled) as cm_pre:
            wait_event(shared_ev, 1.0, pre, raise_on_cancel=True)
        self.assertEqual(cm_pre.exception.reason, "pre")
        self.assertFalse(shared_ev.is_set())

        # Already set event returns True immediately.
        set_ev = threading.Event()
        set_ev.set()
        self.assertTrue(wait_event(set_ev, 0.0, tok))

        # No cancel_token delegates to ev.wait(timeout).
        self.assertFalse(wait_event(shared_ev, 0.005, None))
        self.assertTrue(wait_event(set_ev, 0.005, None))

        # Non-positive timeout with unset event and active token returns False immediately.
        self.assertFalse(wait_event(shared_ev, 0.0, tok))
        self.assertFalse(wait_event(shared_ev, -0.5, tok))

        # Cancelling mid-wait wakes promptly AND leaves shared_ev UNSET.
        tok_mid = CancelToken()
        t_cancel = threading.Timer(0.02, tok_mid.cancel, args=("mid_stop",))
        t_cancel.start()
        t0 = time.monotonic()
        try:
            res = wait_event(shared_ev, 5.0, tok_mid, slice_sec=0.005)
        finally:
            t_cancel.cancel()
            t_cancel.join(timeout=1.0)
        self.assertFalse(res)
        self.assertFalse(shared_ev.is_set(), "cancel MUST NOT pollute shared Event")
        self.assertLess(time.monotonic() - t0, 1.0)

        # Unbounded timeout=None with raise_on_cancel=True raises on mid-wait cancel, event stays unset.
        tok_raise = CancelToken()
        t_cancel2 = threading.Timer(0.02, tok_raise.cancel, args=("abort_unbounded",))
        t_cancel2.start()
        try:
            with self.assertRaises(OperationCancelled) as cm_mid:
                wait_event(shared_ev, None, tok_raise, slice_sec=0.005, raise_on_cancel=True)
            self.assertEqual(cm_mid.exception.reason, "abort_unbounded")
        finally:
            t_cancel2.cancel()
            t_cancel2.join(timeout=1.0)
        self.assertFalse(shared_ev.is_set())

        # Event set mid-wait wakes and returns True.
        ev_wake = threading.Event()
        t_set = threading.Timer(0.015, ev_wake.set)
        t_set.start()
        try:
            self.assertTrue(wait_event(ev_wake, 2.0, tok, slice_sec=0.005))
        finally:
            t_set.cancel()
            t_set.join(timeout=1.0)

        # Timeout expiry returns False.
        self.assertFalse(wait_event(shared_ev, 0.015, tok, slice_sec=0.005))

    def test_deadline_remaining_and_step_timeout(self) -> None:
        now = [100.0]
        clk = lambda: now[0]

        dl = deadline_after(2.5, clock=clk)
        self.assertAlmostEqual(dl, 102.5)
        self.assertAlmostEqual(deadline_after(0.0, clock=clk), 100.0)

        for bad in (-0.01, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                deadline_after(bad, clock=clk)

        self.assertIsNone(remaining(None, clock=clk))
        self.assertAlmostEqual(remaining(dl, clock=clk), 2.5)
        now[0] = 103.0
        self.assertEqual(remaining(dl, clock=clk), 0.0)

        # step_timeout validation & clamping.
        now[0] = 100.0
        self.assertAlmostEqual(step_timeout(1.0, None, clock=clk), 1.0)
        self.assertAlmostEqual(step_timeout(1.0, 102.5, clock=clk), 1.0)
        self.assertAlmostEqual(step_timeout(5.0, 102.5, clock=clk), 2.5)
        self.assertAlmostEqual(step_timeout(5.0, 100.25, min_sec=0.25, clock=clk), 0.25)
        self.assertIsNone(step_timeout(5.0, 100.019, min_sec=0.02, clock=clk))
        self.assertIsNone(step_timeout(5.0, 100.0, min_sec=0.0, clock=clk))
        self.assertIsNone(step_timeout(5.0, 99.0, min_sec=0.0, clock=clk))

        for bad_cap in (0.0, -1.0, math.nan, math.inf, -math.inf):
            with self.assertRaises(ValueError):
                step_timeout(bad_cap, 105.0, clock=clk)
        for bad_min in (-0.01, math.nan, math.inf, -math.inf):
            with self.assertRaises(ValueError):
                step_timeout(1.0, 105.0, min_sec=bad_min, clock=clk)


class TestSpawnCancellable(unittest.TestCase):
    def test_empty_context_isolation_and_operation_cancelled_absorption(self) -> None:
        cv: contextvars.ContextVar[str] = contextvars.ContextVar("test_spawn_cv", default="default")
        reset_tok = cv.set("parent_value")
        try:
            seen: list[tuple[str, int, str]] = []
            unhandled: list[BaseException] = []
            orig_hook = threading.excepthook

            def _capture_hook(args: threading.ExceptHookArgs) -> None:
                if args.exc_value is not None:
                    unhandled.append(args.exc_value)

            threading.excepthook = _capture_hook
            try:
                def _ok(a: int, *, tag: str) -> None:
                    seen.append((cv.get(), a, tag))

                t1 = spawn_cancellable(_ok, args=(7,), kwargs={"tag": "hi"}, name="avi-test-ok")
                t1.join(timeout=2.0)
                self.assertFalse(t1.is_alive())
                self.assertEqual(seen, [("default", 7, "hi")])
                self.assertEqual(t1.name, "avi-test-ok")
                self.assertTrue(t1.daemon)

                # OperationCancelled absorbed silently (no excepthook).
                def _cancelled() -> None:
                    raise OperationCancelled("stop")

                t2 = spawn_cancellable(_cancelled, start=False, daemon=False)
                self.assertFalse(t2.is_alive())
                self.assertFalse(t2.daemon)
                t2.start()
                t2.join(timeout=2.0)
                self.assertEqual(unhandled, [])

                # Other exceptions still reach threading.excepthook normally.
                def _boom() -> None:
                    raise RuntimeError("real_error")

                t3 = spawn_cancellable(_boom)
                t3.join(timeout=2.0)
                self.assertEqual(len(unhandled), 1)
                self.assertIsInstance(unhandled[0], RuntimeError)
                self.assertEqual(str(unhandled[0]), "real_error")
            finally:
                threading.excepthook = orig_hook
        finally:
            cv.reset(reset_tok)


if __name__ == "__main__":
    unittest.main()
