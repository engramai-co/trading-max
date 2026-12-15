"""Summarise matched session contributions and published decision statistics."""

from collections import defaultdict
from datetime import date

from max_connector.contract.facts import CountValue
from max_connector.contract.tools import HoldingArgs, PreTradeCheckArgs
from trading_max.analytics.day_attribution import trading_day

from ..agent.insights import ReviewArgs, review_data
from ..agent.tools import _number as number
from ..projections.day_change import holding_day_changes, within_trading_days
from .portfolio import listing
from .readings import Reading, instant, on, points, ratio


def _opening(read: Reading, attribution: dict) -> float | None:
    baseline = read.data("account/attribution/day_baseline.json")
    if baseline.get("day") != attribution.get("day"):
        return None
    total = 0.0
    for code in read.accounts:
        start = baseline.get("accounts", {}).get(code, {})
        measured = attribution.get("accounts", {}).get(code, {})
        stamp = instant(start.get("captured_at"))
        if not stamp or stamp != instant(measured.get("since")) or "positions" not in start:
            return None
        for row in start["positions"]:
            value = number(row.get("value_gbp"))
            if value is None:
                return None
            total += value
    return total if total > 0 else None


def contributions(read: Reading, *, ticker: str | None = None, since: date | None = None) -> None:
    day = trading_day(read.as_of)
    raw = within_trading_days(read.data("account/attribution/day.json"))
    if (since and since != day) or raw.get("day") != day.isoformat():
        read.gap("Position contributions", "matching_window_unavailable")
        return
    changes = holding_day_changes(raw, read.accounts)
    moves = defaultdict(list)
    for code, rows in changes.items():
        for row, move in zip(read.accounts[code]["positions"], rows, strict=True):
            if (name := listing(row)) and (not ticker or name == ticker):
                moves[name].append(move)
    if ticker and len(moves[ticker]) == 1 and (move := moves[ticker][0]) and move.share is not None:
        read.add(
            "Trading Max session attribution",
            f"{ticker} moved {move.share:+.2%} in GBP on units held since the opening observation on {day}.",
            f"{day} 自首次观测以来持续持有的 {ticker} 份额以英镑计变动 {move.share:+.2%}。",
            ratio("day_return", move.share),
            on("date", day),
        )
    opening = _opening(read, raw)
    if not opening or changes.keys() != read.accounts.keys():
        read.gap("Position contributions", "matched_opening_unavailable")
        return
    amounts = {
        name: sum(move.gbp for move in rows)
        for name, rows in moves.items()
        if rows and all(move and move.gbp is not None for move in rows)
    }
    if not amounts or len(amounts) != len(moves):
        read.gap("Position contributions", "attribution_incomplete")
    for name, amount in sorted(amounts.items(), key=lambda item: -abs(item[1]))[:3]:
        change = 100 * amount / opening
        read.add(
            "Trading Max session attribution",
            f"On {day}, {name} contributed {change:+.2f} pp relative to opening invested assets.",
            f"{day}，按期初已投资资产计算，{name} 贡献 {change:+.2f} 个百分点。",
            points("contribution_today" if ticker else "contribution", change),
            on("date", day),
        )


def decisions(read: Reading, ticker: str, args: HoldingArgs | PreTradeCheckArgs) -> None:
    result = review_data(read.deps, ReviewArgs(scope=read.account, ticker=ticker, limit=1))
    data = result.get("data") or {}
    quality = "verified" if result["status"] == "ok" else "partial"
    if quality == "partial":
        read.gap("Decision history", "decision_history_incomplete")
    if isinstance(args, HoldingArgs):
        if data.get("items"):
            day = date.fromisoformat(data["items"][0]["date"][:10])
            read.add(
                "Trading Max decision review",
                f"The latest recorded {ticker} trade was on {day}.",
                f"{ticker} 最近一笔有记录的交易发生于 {day}。",
                on("last_trade", day),
                quality=quality,
            )
        return
    for row in data.get("habits", []):
        share = row["favourable_fraction"]
        if row["side"] == args.side and share is not None:
            count = row["evaluated"]
            side = "买入" if args.side == "buy" else "卖出"
            read.add(
                "Trading Max decision review",
                f"Of {count} assessed {ticker} {args.side} decisions, {share:.2%} had a positive effect over 20 sessions.",
                f"已评估的 {count} 次 {ticker} {side}决策中，{share:.2%} 在 20 个交易日后影响为正。",
                CountValue(name="evaluated", unit="count", value=count),
                CountValue(name="sessions", unit="count", value=20),
                ratio("favourable_fraction", share),
                quality=quality,
            )
            return
    read.gap("Prior trade outcomes", "no_evaluated_decisions")
