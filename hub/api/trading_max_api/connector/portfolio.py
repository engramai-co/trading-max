"""Scoped positions, published fund allocations and hypothetical portfolio weights."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from functools import cached_property
from math import isclose

from max_connector.contract.tools import ExposureArgs, HoldingArgs, PreTradeCheckArgs
from max_connector.runtime import ToolError
from trading_max.analytics.exposure_history import _countries, exposure_rows
from trading_max.infrastructure.sector_universe import GICS_SECTORS, SECTOR_ALIASES
from trading_max.research.listing import broker_listing
from trading_max.research.venues import YAHOO_SUFFIX_BY_MIC

from ..agent import tools
from ..agent.tools import _number as number
from ..projections.broker import broker_observed_at, positions_observed_at
from .readings import Reading, instant, ratio, symbol

_SECTORS = set(GICS_SECTORS) | {
    "Technology",
    "Consumer Cyclical",
    "Consumer Defensive",
    "Financial Services",
    "Basic Materials",
    "Healthcare",
}


def listing(row: dict) -> str | None:
    qualified = broker_listing(row.get("broker_ticker"))
    if qualified:
        market, ticker = qualified.split(":", 1)
        return symbol(ticker + ".L" if market == "LSE" else ticker)
    return symbol(row.get("ticker"))


def requested_symbol(requested: str) -> str:
    market, _, raw = requested.upper().rpartition(":")
    if market:
        mic = {"US": "XNYS", "NYSE": "XNYS", "NASDAQ": "XNAS", "LSE": "XLON"}.get(market, market)
        suffix = YAHOO_SUFFIX_BY_MIC.get(mic)
        if suffix is None or (not suffix and raw.endswith(".L")):
            raise ToolError("unknown_listing")
        if suffix and not raw.endswith(suffix):
            raw += suffix
    if not symbol(raw):
        raise ToolError("unknown_listing")
    return raw


def _category(by: str, value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if by == "country":
        countries = _countries()
        return countries.get(value.lower()) or (value if value in countries.values() else None)
    if by == "sector":
        value = SECTOR_ALIASES.get(value, value)
        return value if value in _SECTORS else None
    if by == "currency":
        if value in {"GBp", "GBX"}:
            return "GBP"
        return (
            value
            if value.isascii() and value.isalpha() and len(value) == 3 and value.isupper()
            else None
        )
    return symbol(value)


class Portfolio:
    def __init__(self, read: Reading):
        self.read = read
        self.rows: dict[str, list[dict]] = defaultdict(list)
        self.complete = True
        retained = False
        clocks = []
        totals = []
        for code, account in read.accounts.items():
            observed = instant(positions_observed_at(account))
            if observed:
                clocks.append(observed)
            reconciled = account.get("positions_status") in (None, "verified")
            if not reconciled or observed != broker_observed_at(account):
                retained = True
                read.gap("Latest positions", "canonical_positions_retained")
                account = read.data(tools.BROKER)["accounts"][code]
            totals.append(number(account.get("investments_value_gbp")))
            if not isinstance(account.get("positions"), list):
                self.complete = False
                read.gap("Positions", "positions_not_published")
                continue
            for row in account["positions"]:
                if ticker := listing(row):
                    self.rows[ticker].append(row)
                else:
                    self.complete = False
                    read.gap("Positions", "position_identity_missing")
        self.as_of = min(clocks, default=read.as_of)
        self.latest = max(clocks, default=read.as_of)
        self.total = sum(totals) if None not in totals else None
        self.quality = "stale" if retained else "verified" if self.complete else "partial"

    def resolve(self, requested: str) -> str:
        ticker = requested_symbol(requested)
        if ":" not in requested:
            aliases = {
                name
                for name, rows in self.rows.items()
                if name == ticker or any(symbol(r.get("ticker")) == ticker for r in rows)
            }
            if len(aliases) > 1:
                raise ToolError("unknown_listing")
            ticker = next(iter(aliases), ticker)
        if len({r["isin"] for r in self.rows.get(ticker, ()) if r.get("isin")}) > 1:
            raise ToolError("unknown_listing")
        return ticker

    @cached_property
    def published_funds(self) -> dict:
        raw = self.read.data(tools.LOOKTHROUGH)
        return raw if raw.get("available") is True else {}

    @cached_property
    def fund_date(self) -> datetime | None:
        return instant(self.published_funds.get("brokerAsOf"))

    @cached_property
    def lookthrough_issue(self) -> str | None:
        if self.read.scope != "all":
            return "all_accounts_only"
        if not self.published_funds:
            return "lookthrough_unavailable"
        basis = number(self.published_funds.get("investedValueGbp"))
        if (
            basis is None
            or basis <= 0
            or self.total is None
            or self.total <= 0
            or not isclose(basis, self.total, abs_tol=0.01)
            or self.fund_date not in (self.latest, self.read.as_of)
        ):
            return "lookthrough_basis_mismatch"
        return None

    @cached_property
    def funds(self) -> dict:
        if self.read.scope == "all" and self.lookthrough_issue:
            return {}
        return self.published_funds

    @cached_property
    def fund_tickers(self) -> set[str]:
        sources = self.funds.get("fundPositions", self.funds.get("sources", []))
        return {s for row in sources if (s := symbol(row.get("ticker")))}

    def company(self, ticker: str) -> dict:
        if ticker.removesuffix(".L") in self.fund_tickers:
            return {}
        lines = self.rows.get(ticker, ())
        ids = {r["isin"] for r in lines if r.get("isin")}
        matches = [
            row
            for row in self.funds.get("positions", [])
            if row.get("securityType") != "ETF"
            and (
                row["isin"] in ids
                if ids and row.get("isin")
                else symbol(row.get("ticker")) == ticker
            )
        ]
        return matches[0] if len(matches) == 1 else {}

    @cached_property
    def profiles(self) -> dict:
        return self.read.data(tools.FUNDAMENTALS)

    def category(self, ticker: str, by: str) -> str | None:
        if by == "company":
            return ticker
        lines = self.rows.get(ticker, ())
        if by == "currency":
            currencies = {_category(by, row.get("price_currency")) for row in lines}
            return currencies.pop() if len(currencies) == 1 else None
        if ticker.removesuffix(".L") in self.fund_tickers:
            return None
        company = self.company(ticker)
        label = (
            (company.get("gics") or {}).get("sectorName")
            if by == "sector"
            else company.get("country")
        )
        if category := _category(by, label):
            return category
        profile = tools._ticker_row(self.profiles, ticker) or {}
        return _category(by, profile.get(by))

    def direct_weights_available(self) -> bool:
        read = self.read
        if read.scope == "all" and (
            read.retained_totals
            or any(
                row.get("status") in {"retained", "unavailable"}
                for row in read.data("account/nav/status.json").values()
            )
        ):
            read.gap("Direct weights", "account_balances_not_aligned")
            return False
        return True

    def weight(self, ticker: str) -> float | None:
        values = [number(row.get("current_value_gbp")) for row in self.rows.get(ticker, ())]
        if self.total is None or self.total <= 0 or None in values:
            return None
        return sum(values) / self.total

    def coverage(self) -> bool:
        coverage = number(self.funds.get("lookthroughCoveragePct"))
        if coverage is None:
            self.read.gap("Fund look-through", "coverage_unavailable")
            return False
        complete = coverage >= 0.99995 and not (
            self.funds.get("warnings") or self.read.refs[tools.LOOKTHROUGH].warnings
        )
        if not complete:
            self.read.gap("Fund look-through", "lookthrough_incomplete")
        self.read.add(
            "Trading Max fund look-through",
            f"Look-through covers {coverage:.2%} of invested assets.",
            f"穿透数据覆盖已投资资产的 {coverage:.2%}。",
            ratio("coverage", coverage),
            as_of=self.fund_date,
            quality="verified" if complete else "partial",
        )
        return complete

    def allocations(self, by: str) -> dict[str, float]:
        field = {"company": "ticker", "sector": "industry", "country": "country"}[by]
        weights: dict[str, float] = defaultdict(float)
        rows = exposure_rows(self.funds, by)
        occurrences = Counter(symbol(row.get("ticker")) for row in rows) if by == "company" else {}
        for row in rows:
            label = _category(by, row.get(field))
            if by == "company" and (
                label in self.fund_tickers
                or row.get("securityType") == "ETF"
                or occurrences[label] > 1
            ):
                label = None
            weight = number(row.get("allocationPct"))
            if label and weight is not None:
                weights[label] += weight
            else:
                self.read.gap("Exposure", "unclassified_exposure")
        return weights

    def exposure(self, args: ExposureArgs) -> None:
        read = self.read
        through = args.lookthrough
        if through:
            reason = (
                "currency_lookthrough_unavailable"
                if args.by == "currency"
                else self.lookthrough_issue
            )
            if reason:
                read.gap("Fund look-through", reason)
                through = False
        if through:
            weights = self.allocations(args.by)
            quality = "verified" if self.coverage() else "partial"
            stamp = self.fund_date
        else:
            if not self.direct_weights_available():
                return
            weights = defaultdict(float)
            for ticker in self.rows:
                weight = self.weight(ticker)
                label = self.category(ticker, args.by)
                if weight is not None and label:
                    weights[label] += weight
                else:
                    read.gap("Direct exposure", "unclassified_exposure")
            stamp, quality = self.as_of, self.quality
        if not weights:
            read.gap("Exposure", "exposure_dimension_unavailable")
            return
        en = "including funds" if through else "direct positions"
        zh = "含基金穿透" if through else "直接持仓"
        dimension = "quote currency" if args.by == "currency" else args.by
        label_zh = {
            "company": "证券",
            "sector": "板块",
            "country": "国家或地区",
            "currency": "报价货币",
        }[args.by]
        source = "Trading Max fund look-through" if through else "Trading 212 positions"
        covered = sum(weights.values())
        if covered < 0.99995:
            read.gap("Exposure", "incomplete_classification")
        read.add(
            source,
            f"{covered:.2%} of invested assets are classified by {dimension} ({en}).",
            f"按{label_zh}分类的数据覆盖已投资资产的 {covered:.2%}（{zh}）。",
            ratio("classified_coverage" if through else "coverage", covered),
            as_of=stamp,
            quality="partial" if covered < 0.99995 else quality,
        )
        for label, weight in sorted(weights.items(), key=lambda item: -item[1])[: args.limit]:
            read.add(
                source,
                f"{label} accounts for {weight:.2%} of invested assets by {dimension} ({en}).",
                f"按{label_zh}分类，{label} 占已投资资产的 {weight:.2%}（{zh}）。",
                ratio("weight", weight),
                as_of=stamp,
                quality=quality,
            )

    def position(self, ticker: str, args: HoldingArgs | PreTradeCheckArgs) -> None:
        read = self.read
        lines = self.rows.get(ticker, ())
        if not lines:
            if isinstance(args, HoldingArgs) or args.side == "sell":
                raise ToolError("not_held")
            if not (read.scope == "all" and self.company(ticker)) and not (
                tools._ticker_row(self.profiles, ticker)
                or tools._ticker_row(read.data(tools.TECHNICAL), ticker)
            ):
                raise ToolError("unknown_listing")
        direct = None
        if self.direct_weights_available():
            direct = self.weight(ticker)
            if direct is None:
                read.gap("Direct weight", "position_value_unavailable")
                return
            read.add(
                "Trading 212 positions",
                f"{ticker} represents {direct:.2%} of invested assets directly.",
                f"{ticker} 直接持仓占已投资资产的 {direct:.2%}。",
                ratio("direct_weight", direct),
                as_of=self.as_of,
                quality=self.quality,
            )
        through = None
        if self.lookthrough_issue:
            read.gap("Fund look-through", self.lookthrough_issue)
        elif (through := number(self.company(ticker).get("allocationPct"))) is None:
            read.gap("Fund look-through", "lookthrough_unavailable")
        else:
            complete = self.coverage()
            read.add(
                "Trading Max fund look-through",
                f"Including funds, {ticker} represents {through:.2%} of invested assets.",
                f"计入基金穿透后，{ticker} 占已投资资产的 {through:.2%}。",
                ratio("lookthrough_weight", through),
                as_of=self.fund_date,
                quality="verified" if complete else "partial",
            )
        if isinstance(args, PreTradeCheckArgs):
            if direct is not None:
                self.trade(args, ticker, direct, through)
            return
        costs = [number(row.get("total_cost_gbp")) for row in lines]
        if None in costs or sum(costs) <= 0:
            read.gap("Open position return", "cost_basis_unavailable")
            return
        values = [number(row.get("current_value_gbp")) for row in lines]
        if None in values:
            read.gap("Open position return", "position_value_unavailable")
            return
        gain = sum(values) / sum(costs) - 1
        read.add(
            "Trading 212 positions",
            f"The unrealised return on the open {ticker} position is {gain:+.2%} in GBP.",
            f"{ticker} 当前持仓以英镑计的未实现回报率为 {gain:+.2%}。",
            ratio("return_since_purchase", gain),
            as_of=self.as_of,
            quality=self.quality,
        )

    def trade(
        self, args: PreTradeCheckArgs, ticker: str, direct: float, through: float | None
    ) -> None:
        read = self.read
        change = args.weight_change
        buy = args.side == "buy"
        if change is None:
            read.gap("Trade size", "size_not_given")
            return
        if not buy and change > direct:
            raise ToolError("invalid_arguments", "weight_change exceeds the direct position")

        def after(weight: float) -> float:
            return (weight + change) / (1 + change) if buy else weight - change

        en = (
            f"Buying {ticker} with new money equal to {change:.2%} of invested assets"
            if buy
            else f"Selling {ticker} equal to {change:.2%} of invested assets and keeping the proceeds as cash"
        )
        zh = (
            f"以相当于已投资资产 {change:.2%} 的新增资金买入 {ticker}"
            if buy
            else f"卖出相当于已投资资产 {change:.2%} 的 {ticker} 并保留所得现金"
        )
        read.add(
            "Trading Max hypothetical trade",
            f"{en} would leave a direct weight of {after(direct):.2%}.",
            f"{zh}，直接持仓占比将为 {after(direct):.2%}。",
            ratio("weight_change", change),
            ratio("direct_weight_after", after(direct)),
            as_of=self.as_of,
            quality=self.quality,
        )
        if read.scope != "all" or not self.published_funds:
            read.gap("Sector and country shifts", "lookthrough_unavailable")
            return
        if self.lookthrough_issue:
            return
        for by in ("lookthrough", "sector", "country"):
            label = ticker if by == "lookthrough" else self.category(ticker, by)
            weight = through if by == "lookthrough" else self.allocations(by).get(label)
            if weight is None or (not buy and weight < change):
                read.gap(f"Projected {by} weight", "exposure_unavailable")
                continue
            read.add(
                "Trading Max hypothetical trade",
                f"{en} would move {label} exposure including funds from {weight:.2%} to {after(weight):.2%}.",
                f"{zh}，计入基金穿透后，{label} 占比将从 {weight:.2%} 变为 {after(weight):.2%}。",
                ratio("trade_size", change),
                ratio(f"{by}_weight", weight),
                ratio(f"{by}_weight_after", after(weight)),
                quality="partial" if read.missing else "verified",
            )
