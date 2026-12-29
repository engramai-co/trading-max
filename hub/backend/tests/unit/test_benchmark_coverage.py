from datetime import UTC, datetime

import pytest
from trading_max.analytics.performance import PerformancePoint
from trading_max.application.performance_stages import _benchmark_returns


def returns(days, prices):
    points = [
        PerformancePoint(as_of=datetime.fromisoformat(day).replace(tzinfo=UTC), value=100)
        for day in days
    ]
    return _benchmark_returns(
        points,
        {
            "benchmark_currency": "GBP",
            "benchmark_return_basis": "auto_adjusted_close",
            "benchmark_series": {"VOO": [{"date": d, "close": c} for d, c in prices.items()]},
        },
    )


@pytest.mark.parametrize("missing", ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"])
def test_missing_equity_or_fx_close_breaks_coverage(missing):
    days = ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"]
    prices = dict.fromkeys(["2026-11-23", *days, "2026-11-30"], 100)
    del prices[missing]
    assert returns(days, prices) is None


def test_a_missing_equity_close_is_required_even_when_fx_is_not_due():
    prices = {"2026-04-02": 100, "2026-04-07": 102}
    assert returns(["2026-04-02", "2026-04-06", "2026-04-07"], prices) is None


def test_a_weekend_cannot_bridge_a_missing_friday_or_supply_a_second_quote():
    prices = {"2026-01-08": 100, "2026-01-12": 102}
    assert returns(["2026-01-08", "2026-01-10", "2026-01-12"], prices) is None
    assert returns(["2026-01-09", "2026-01-10"], {"2026-01-09": 100}) is None


def test_closed_days_keep_the_previous_close_in_the_same_nav_intervals():
    days = ["2025-12-31", "2026-01-01", "2026-01-02", "2026-01-04", "2026-01-05"]
    prices = {"2025-12-31": 100, "2026-01-02": 110, "2026-01-05": 99}
    assert returns(days, prices) == pytest.approx([0, 0.1, 0, -0.1])


@pytest.mark.parametrize(
    ("opening", "prior", "next_day"),
    [("2026-01-03", "2026-01-02", "2026-01-05"), ("2026-01-01", "2025-12-31", "2026-01-02")],
)
def test_opening_on_a_closed_day_uses_the_latest_confirmed_close(opening, prior, next_day):
    days = [opening, next_day, "2026-01-06"]
    prices = {next_day: 110, prior: 100, "2025-12-30": 90, "2026-01-06": 99}
    assert returns(days, prices) == pytest.approx([0.1, -0.1])


def test_opening_cannot_use_a_future_quote_or_skip_a_missing_close():
    days = ["2026-01-03", "2026-01-05", "2026-01-06"]
    prices = {"2026-01-05": 110, "2026-01-06": 99}
    assert returns(days, prices) is None
    assert returns(days, {"2025-12-31": 100, **prices}) is None
    earlier = {"2025-12-31": 99, "2026-01-02": 100}
    assert returns(["2026-01-03", "2026-01-04"], earlier) is None
