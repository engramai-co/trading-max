from __future__ import annotations

from functools import lru_cache

import pytest
from trading_max import stage_timing
from trading_max.research.calendar import market_calendar
from trading_max.stage_timing import measure_stages, stage, staged


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(stage_timing, "perf_counter", fake)
    return fake


def test_an_inner_stage_pauses_the_outer_stage(clock: FakeClock) -> None:
    with measure_stages() as measured, stage("compute"):
        clock.now += 1.0
        with stage("artifact_read"):
            clock.now += 2.0
        clock.now += 3.0
    assert measured.seconds == {"compute": 4.0, "artifact_read": 2.0}


def test_a_stage_closes_when_its_body_raises(clock: FakeClock) -> None:
    with measure_stages() as measured:
        with pytest.raises(ValueError), stage("calendar"):
            clock.now += 1.5
            raise ValueError
        with stage("event_index"):
            clock.now += 0.5
    assert measured.seconds == {"calendar": 1.5, "event_index": 0.5}


def test_staged_functions_run_unchanged_without_a_measurement() -> None:
    @staged("compute")
    def double(value: int) -> int:
        return value * 2

    assert double(4) == 8
    with measure_stages() as measured:
        assert double(5) == 10
    assert set(measured.seconds) == {"compute"}


def test_a_cached_stage_times_only_cache_misses(clock: FakeClock) -> None:
    calls = []

    @lru_cache(maxsize=4)
    @staged("calendar")
    def build(name: str) -> str:
        calls.append(name)
        clock.now += 2.0
        return name

    with measure_stages() as measured:
        build("XLON")
        build("XLON")
    assert calls == ["XLON"]
    assert measured.seconds == {"calendar": 2.0}
    assert callable(market_calendar.cache_clear)
