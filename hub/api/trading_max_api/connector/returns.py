"""Read daily time-weighted returns and match benchmarks on published dates."""

from __future__ import annotations

from datetime import date

from max_connector.contract.tools import BriefArgs, PerformanceArgs
from max_connector.runtime import ToolError
from trading_max.portfolio_math import (
    NavPoint,
    Scope,
    benchmark_comparison,
    drawdowns,
    history_window,
    in_range,
    minimum_observed,
    nav_number,
    period_return,
)

from ..agent.tools import TECHNICAL
from ..dashboard import benchmark_series, risk_metrics
from ..history_reader import daily_nav
from .portfolio import requested_symbol
from .readings import Reading, on, points, ratio


def _comparison(read: Reading, requested: str | None, rows: list[NavPoint], scope: Scope) -> None:
    if requested is None:
        metrics = read.data("account/synthetic_nav_metrics.json")
        defaults = {risk_metrics(metrics.get(code, {}))["benchmark"] for code in read.accounts}
        if len(defaults) != 1:
            read.gap("Benchmark", "no_common_benchmark")
            return
        requested = defaults.pop()
    try:
        ticker = requested_symbol(requested)
    except ToolError:
        read.gap("Benchmark", "benchmark_unavailable")
        return
    raw = read.data(TECHNICAL)
    prices = benchmark_series(raw)
    if ticker not in prices:
        read.gap("Benchmark", "benchmark_unavailable")
        return
    if raw.get("benchmark_currency") != "GBP" or raw.get("benchmark_return_basis") not in {
        "auto_adjusted_close",
        "adjusted_price_gbp",
    }:
        read.gap("Benchmark", "benchmark_basis_unavailable")
        return
    comparison = benchmark_comparison(rows, scope, prices, [ticker])
    shared = comparison["points"]
    if not comparison["comparisons"]:
        read.gap("Benchmark", "benchmark_and_twr_dates_do_not_align")
        return
    portfolio = period_return(
        nav_number(shared[0], scope, "Twr"), nav_number(shared[-1], scope, "Twr")
    )
    if portfolio is None:
        read.gap("Benchmark", "daily_twr_endpoints_missing")
        return
    benchmark = comparison["comparisons"][0]["values"][-1]
    difference = (portfolio - benchmark) * 100
    start, end = (date.fromisoformat(row["date"]) for row in (shared[0], shared[-1]))
    partial = len(shared) < len(rows)
    if partial:
        read.gap("Benchmark", "partial_date_overlap")
    read.add(
        "Trading Max benchmark comparison",
        f"From {start} to {end} in GBP, the portfolio returned {portfolio:+.2%} and "
        f"{ticker} returned {benchmark:+.2%}, a gap of {difference:+.2f} pp.",
        f"{start} 至 {end}，以英镑计，组合回报 {portfolio:+.2%}，"
        f"{ticker} 回报 {benchmark:+.2%}，相差 {difference:+.2f} 个百分点。",
        ratio("matched_return", portfolio),
        ratio("benchmark_return", benchmark),
        points("difference", difference),
        on("start", start),
        on("end", end),
        as_of=end,
        quality="partial" if partial else "verified",
    )


def returns(read: Reading, args: PerformanceArgs | BriefArgs) -> None:
    scope: Scope = "total" if read.scope == "all" else read.scope
    try:
        daily = daily_nav(read.deps.store, read.manifest, read.accounts, scope=scope)
    except FileNotFoundError:
        read.gap("Daily returns", "history_unavailable")
        return
    if not daily:
        read.gap("Daily returns", "history_unavailable")
        return
    rows = [point.model_dump(mode="json", by_alias=True) for point in daily]
    since = args.since if isinstance(args, BriefArgs) else None
    window = args.range if isinstance(args, PerformanceArgs) else "1D"
    partial = False
    if since and since.isoformat() != rows[-1]["date"]:
        partial = since.isoformat() < rows[0]["date"]
        rows = [row for row in rows if row["date"] >= since.isoformat()]
    elif window == "1D":
        rows = rows[-2:]
    else:
        name = "1W" if window == "5D" else window
        start_day = history_window(name, rows[-1]["date"]).get("startDay")
        partial = bool(start_day and rows[0]["date"] > start_day)
        rows = in_range(rows, name)
    observed = [row for row in rows if nav_number(row, scope, "Twr") is not None]
    if len(observed) < 2 or observed[-1] != rows[-1]:
        read.gap("Daily returns", "daily_twr_endpoints_missing")
        return
    series = [nav_number(row, scope, "Twr") for row in observed]
    result = period_return(series[0], series[-1])
    if result is None:
        read.gap("Daily returns", "daily_twr_endpoints_missing")
        return
    start, end = (date.fromisoformat(row["date"]) for row in (observed[0], observed[-1]))
    partial |= len(observed) < len(rows)
    if partial:
        read.gap("Daily returns", "limited_observation_coverage")
    quality = "partial" if partial else "verified"
    read.add(
        "Trading Max daily NAV",
        f"From {start} to {end}, the time-weighted return in GBP was {result:+.2%}.",
        f"{start} 至 {end}，以英镑计的时间加权回报率为 {result:+.2%}。",
        ratio("return", result),
        on("start", start),
        on("end", end),
        as_of=end,
        quality=quality,
    )
    if isinstance(args, PerformanceArgs):
        drawdown = minimum_observed(drawdowns(series, compounded=True))
        if drawdown is not None:
            read.add(
                "Trading Max daily NAV",
                f"From {start} to {end}, the maximum observed daily drawdown was {drawdown:.2%}.",
                f"{start} 至 {end}，按每日回报计算的最大回撤为 {drawdown:.2%}。",
                ratio("max_drawdown", drawdown),
                on("start", start),
                on("end", end),
                as_of=end,
                quality=quality,
            )
        _comparison(read, args.benchmark, observed, scope)
