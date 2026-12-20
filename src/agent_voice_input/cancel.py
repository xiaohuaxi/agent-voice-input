"""Zero-dependency cooperative cancellation, monotonic deadlines, and thread root helpers."""
from __future__ import annotations

import contextlib
import contextvars
import math
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence


class OperationCancelled(BaseException):
    """Cooperative cancellation signal (BaseException to bypass broad ``except Exception``)."""

    def __init__(
        self,
        reason: str = "",
        *,
        retries_used: int = 0,
        retry_reasons: Sequence[str] = (),
    ) -> None:
        self.reason: str = reason
        self.retries_used: int = max(0, int(retries_used))
        self.retry_reasons: tuple[str, ...] = tuple(retry_reasons)
        super().__init__(reason)


class CancelToken:
    """Thread-safe three-state cancellation & commit token (ACTIVE -> CANCELLED | COMMITTED)."""

    ACTIVE: int = 0
    CANCELLED: int = 1
    COMMITTED: int = 2

    __slots__ = ("_lock", "_state", "_reason", "_next_id", "_hooks", "_events")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = 0  # 0: ACTIVE, 1: CANCELLED, 2: COMMITTED
        self._reason = ""
        self._next_id = 0
        self._hooks: dict[int, Callable[[], None]] = {}
        self._events: set[threading.Event] = set()

    @property
    def state(self) -> int:
        with self._lock:
            return self._state

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    def is_cancelled(self) -> bool:
        with self._lock:
            return self._state == 1

    def is_committed(self) -> bool:
        with self._lock:
            return self._state == 2

    def checkpoint(self) -> None:
        """Raise ``OperationCancelled`` if this token has been cancelled."""
        with self._lock:
            if self._state == 1:
                raise OperationCancelled(self._reason)

    def try_commit(self) -> bool:
        """Atomically transition ACTIVE -> COMMITTED. Returns False if already CANCELLED."""
        with self._lock:
            if self._state == 1:
                return False
            if self._state == 0:
                self._state = 2
                self._hooks.clear()
                self._events.clear()
            return True

    def _mark_cancelled_locked(
        self, reason: str
    ) -> tuple[bool, bool, list[threading.Event], list[Callable[[], None]]]:
        with self._lock:
            if self._state == 2:
                return False, True, [], []
            if self._state != 0:
                return False, False, [], []
            self._state = 1
            self._reason = reason or "cancelled"
            events = list(self._events)
            hooks = list(self._hooks.values())
            self._events.clear()
            self._hooks.clear()
            return True, False, events, hooks

    def mark_cancelled(
        self, reason: str = "cancelled"
    ) -> tuple[bool, list[threading.Event], list[Callable[[], None]]]:
        """Atomically transition ACTIVE -> CANCELLED without firing bound events/hooks yet."""
        did_cancel, _, events, hooks = self._mark_cancelled_locked(reason or "cancelled")
        return did_cancel, events, hooks

    @staticmethod
    def fire_cancel_callbacks(
        events: Sequence[threading.Event],
        hooks: Sequence[Callable[[], None]],
    ) -> None:
        """Fire events and abort hooks collected from ``mark_cancelled`` outside caller locks."""
        for ev in events:
            try:
                ev.set()
            except Exception:
                pass
        for fn in hooks:
            try:
                fn()
            except Exception:
                pass

    @staticmethod
    def cancel_many(
        tokens: Sequence[CancelToken],
        reason: str = "cancelled",
    ) -> tuple[list[CancelToken], list[CancelToken]]:
        """Transition ALL active tokens to CANCELLED BEFORE firing any event or abort hook."""
        cancelled: list[CancelToken] = []
        committed: list[CancelToken] = []
        events: list[threading.Event] = []
        hooks: list[Callable[[], None]] = []
        eff_reason = reason or "cancelled"
        for tok in tokens:
            did_cancel, was_committed, evs, hks = tok._mark_cancelled_locked(eff_reason)
            if did_cancel:
                cancelled.append(tok)
                events.extend(evs)
                hooks.extend(hks)
            elif was_committed:
                committed.append(tok)
        CancelToken.fire_cancel_callbacks(events, hooks)
        return cancelled, committed

    def cancel(self, reason: str = "cancelled") -> bool:
        """Atomically transition ACTIVE -> CANCELLED and fire bound events/hooks outside lock."""
        cancelled, _ = CancelToken.cancel_many((self,), reason)
        return bool(cancelled)

    def register_abort(self, fn: Callable[[], None]) -> int:
        fire_now = False
        hid = 0
        with self._lock:
            if self._state == 1:
                fire_now = True
            elif self._state == 0:
                self._next_id += 1
                hid = self._next_id
                self._hooks[hid] = fn
        if fire_now:
            try:
                fn()
            except Exception:
                pass
        return hid

    def unregister_abort(self, hook_id: int) -> None:
        if not hook_id:
            return
        with self._lock:
            self._hooks.pop(hook_id, None)

    @contextlib.contextmanager
    def on_cancel(self, fn: Callable[[], None]) -> Iterator[None]:
        """Register a non-blocking abort hook for the block, auto-unbinding on exit."""
        hid = self.register_abort(fn)
        try:
            yield
        finally:
            self.unregister_abort(hid)

    @contextlib.contextmanager
    def child(self) -> Iterator[CancelToken]:
        """Create a one-way parent->child linked token, unlinking from parent on exit."""
        tok = CancelToken()
        hid = self.register_abort(lambda: tok.cancel(self.reason))
        try:
            yield tok
        finally:
            self.unregister_abort(hid)

    def bind_event(self, ev: threading.Event) -> None:
        set_now = False
        with self._lock:
            if self._state == 1:
                set_now = True
            elif self._state == 0:
                self._events.add(ev)
        if set_now:
            ev.set()

    def unbind_event(self, ev: threading.Event) -> None:
        with self._lock:
            self._events.discard(ev)


def combine_cancel_check(
    is_cancelled: Callable[[], bool] | None,
    cancel_token: CancelToken | None,
) -> Callable[[], bool] | None:
    if cancel_token is None:
        return is_cancelled
    if is_cancelled is None:
        return cancel_token.is_cancelled
    return lambda: cancel_token.is_cancelled() or is_cancelled()


def sleep_cooperative(
    seconds: float,
    cancel_token: CancelToken | None = None,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    is_cancelled: Callable[[], bool] | None = None,
) -> None:
    if seconds <= 0:
        return
    if (cancel_token is not None and cancel_token.is_cancelled()) or (
        is_cancelled is not None and is_cancelled()
    ):
        return
    if sleep_fn is time.sleep and cancel_token is not None:
        ev = threading.Event()
        cancel_token.bind_event(ev)
        try:
            if is_cancelled is None:
                ev.wait(seconds)
                return
            end_ev = time.monotonic() + seconds
            while True:
                if is_cancelled() or ev.is_set():
                    return
                rem_ev = end_ev - time.monotonic()
                if rem_ev <= 0:
                    return
                if ev.wait(min(0.05, rem_ev)):
                    return
        finally:
            cancel_token.unbind_event(ev)
    if sleep_fn is not time.sleep or is_cancelled is None or seconds <= 0.1:
        sleep_fn(seconds)
        return
    end = time.monotonic() + seconds
    while True:
        if is_cancelled():
            return
        rem = end - time.monotonic()
        if rem <= 0:
            return
        sleep_fn(min(0.05, rem))


def wait_event(
    ev: threading.Event,
    timeout: float | None = None,
    cancel_token: CancelToken | None = None,
    *,
    slice_sec: float = 0.05,
    raise_on_cancel: bool = False,
) -> bool:
    """Wait for ``ev`` cooperatively without mutating ``ev`` on cancellation."""
    if cancel_token is not None and cancel_token.is_cancelled():
        if raise_on_cancel:
            cancel_token.checkpoint()
        return False
    if ev.is_set():
        return True
    if cancel_token is None:
        return ev.wait(timeout)
    if timeout is not None and timeout <= 0.0:
        return False
    step = max(0.001, float(slice_sec))
    end = None if timeout is None else (time.monotonic() + float(timeout))
    while True:
        if cancel_token.is_cancelled():
            if raise_on_cancel:
                cancel_token.checkpoint()
            return False
        if end is None:
            wait_s = step
        else:
            rem = end - time.monotonic()
            if rem <= 0.0:
                return ev.is_set()
            wait_s = min(step, rem)
        if ev.wait(wait_s):
            return True


def deadline_after(seconds: float, *, clock: Callable[[], float] = time.monotonic) -> float:
    """Return monotonic deadline ``seconds`` from now; requires finite ``seconds >= 0``."""
    val = float(seconds)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"seconds must be finite and >= 0, got {seconds!r}")
    return clock() + val


def remaining(
    deadline: float | None, *, clock: Callable[[], float] = time.monotonic
) -> float | None:
    """Return non-negative seconds remaining until ``deadline``, or None when unbounded."""
    if deadline is None:
        return None
    return max(0.0, deadline - clock())


def step_timeout(
    cap_sec: float,
    deadline: float | None,
    *,
    min_sec: float = 0.02,
    clock: Callable[[], float] = time.monotonic,
) -> float | None:
    """Clamp ``cap_sec`` against ``deadline``; return None when remaining < ``min_sec``."""
    cap = float(cap_sec)
    if not math.isfinite(cap) or cap <= 0.0:
        raise ValueError(f"cap_sec must be finite and > 0, got {cap_sec!r}")
    floor = float(min_sec)
    if not math.isfinite(floor) or floor < 0.0:
        raise ValueError(f"min_sec must be finite and >= 0, got {min_sec!r}")
    if deadline is None:
        return cap
    rem = deadline - clock()
    if rem < floor or rem <= 0.0:
        return None
    return min(cap, rem)


def spawn_cancellable(
    target: Callable[..., Any],
    *,
    args: tuple[Any, ...] = (),
    kwargs: Mapping[str, Any] | None = None,
    name: str | None = None,
    daemon: bool = True,
    start: bool = True,
) -> threading.Thread:
    """Spawn a thread in an empty ContextVar context, absorbing ``OperationCancelled``."""
    call_kwargs = dict(kwargs) if kwargs else {}

    def _runner() -> None:
        try:
            contextvars.Context().run(target, *args, **call_kwargs)
        except OperationCancelled:
            return

    th = threading.Thread(target=_runner, name=name, daemon=daemon)
    if start:
        th.start()
    return th
