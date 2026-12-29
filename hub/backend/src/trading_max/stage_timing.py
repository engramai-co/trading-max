"""Opt-in wall-clock breakdown of a call into named stages, used by the MaxAI tool benchmark."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from threading import Event
from time import perf_counter


class StageClock:
    """Exclusive time per stage: an inner stage pauses the stage around it."""

    def __init__(self, on_finish: Callable[[dict[str, float]], None] | None = None) -> None:
        self.on_finish = on_finish
        self.seconds: dict[str, float] = {}
        self._open: list[list] = []
        self.worker_started = False
        self.worker_finished = Event()
        self.worker_finished_at = 0.0

    def in_worker[**P, R](self, function: Callable[P, R]) -> Callable[P, R]:
        queued_at = perf_counter()

        def timed(*args: P.args, **kwargs: P.kwargs) -> R:
            self.seconds["thread_queue"] = perf_counter() - queued_at
            self.worker_started = True
            try:
                return function(*args, **kwargs)
            finally:
                self.worker_finished_at = perf_counter()
                self.worker_finished.set()
                if self.on_finish is not None:
                    self.on_finish(self.seconds)

        return timed

    def enter(self, name: str) -> None:
        now = perf_counter()
        if self._open:
            self._charge(self._open[-1], now)
        self._open.append([name, now])

    def leave(self) -> None:
        now = perf_counter()
        self._charge(self._open.pop(), now)
        if self._open:
            self._open[-1][1] = now

    def _charge(self, entry: list, now: float) -> None:
        name, started = entry
        self.seconds[name] = self.seconds.get(name, 0.0) + now - started
        entry[1] = now


_active: ContextVar[StageClock | None] = ContextVar("trading_max_stage_clock", default=None)


def measured_worker[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    clock = _active.get()
    return clock.in_worker(function) if clock is not None else function


@contextmanager
def stage(name: str) -> Iterator[None]:
    clock = _active.get()
    if clock is None:
        yield
        return
    clock.enter(name)
    try:
        yield
    finally:
        clock.leave()


def staged[**P, R](name: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def decorate(function: Callable[P, R]) -> Callable[P, R]:
        @wraps(function)
        def timed(*args: P.args, **kwargs: P.kwargs) -> R:
            if _active.get() is None:
                return function(*args, **kwargs)
            with stage(name):
                return function(*args, **kwargs)

        return timed

    return decorate


@contextmanager
def measure_stages(
    on_finish: Callable[[dict[str, float]], None] | None = None,
) -> Iterator[StageClock]:
    clock = StageClock(on_finish)
    token = _active.set(clock)
    try:
        yield clock
    finally:
        _active.reset(token)
