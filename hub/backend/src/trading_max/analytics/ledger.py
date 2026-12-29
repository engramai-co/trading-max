"""Pure, side-effect-free Trading 212 ledger primitives.

The durable account stages pass approved export paths into these functions.
This module deliberately contains no report writing, plotting, or path
discovery.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
from typing import Any

import pandas as pd

from trading_max.domain.transaction_actions import DIVIDENDS, RETURN_OF_CAPITAL, trade_side
from trading_max.domain.transaction_identity import CASH_ONLY_ACTIONS, reconcile_export_rows
from trading_max.ingestion.brokers.trading212 import CASH_EXPORT_COLUMNS
from trading_max.reference.quote_units import major_quote_unit
from trading_max.research.listing import broker_listing

from .fx import FxResolver, normalized_currency, resolve_fx
from .trade_prices import average_fill_price, record_price_fx


def is_buy(action: object) -> bool:
    return trade_side(action) == "buy"


def is_sell(action: object) -> bool:
    return trade_side(action) == "sell"


def is_stock_split_close(action: object) -> bool:
    return str(action).strip().lower() == "stock split close"


def is_stock_split_open(action: object) -> bool:
    return str(action).strip().lower() == "stock split open"


def is_dividend(action: object) -> bool:
    return str(action).strip().lower() in DIVIDENDS


def is_capital_return(action: object) -> bool:
    return str(action).strip().lower() == RETURN_OF_CAPITAL


def _json_safe(value: object) -> object:
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def load_transactions(paths: Iterable[Path]) -> pd.DataFrame:
    source_paths = tuple(Path(path).expanduser().resolve() for path in paths)
    if not source_paths:
        raise FileNotFoundError("no Trading 212 exports were supplied")
    missing = [path for path in source_paths if not path.is_file()]
    if missing:
        raise FileNotFoundError(
            "missing Trading 212 export(s): " + ", ".join(str(path) for path in missing)
        )
    columns = {}
    exports = []
    for path in source_paths:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            columns.update(dict.fromkeys(reader.fieldnames or []))
            exports.append(list(reader))
    combined = pd.DataFrame(reconcile_export_rows(exports), columns=list(columns))
    required = {"Action", "Time (UTC)", "Ticker", "No. of shares", "Total"}
    missing_columns = sorted(required - set(combined.columns))
    if missing_columns and (
        not CASH_EXPORT_COLUMNS.issubset(combined.columns)
        or not combined["Action"]
        .fillna("")
        .astype(str)
        .str.strip()
        .str.lower()
        .isin(CASH_ONLY_ACTIONS)
        .all()
    ):
        raise ValueError(f"Trading 212 export is missing columns: {missing_columns}")

    combined["Time"] = pd.to_datetime(combined["Time (UTC)"], utc=True, errors="coerce")
    if combined["Time"].isna().any():
        raise ValueError("Trading 212 export contains an invalid Time (UTC) value")
    if "Ticker" not in combined:
        combined["Ticker"] = pd.Series(pd.NA, index=combined.index, dtype="object")
    combined["Shares"] = (
        pd.to_numeric(combined["No. of shares"], errors="coerce")
        if "No. of shares" in combined
        else pd.Series(float("nan"), index=combined.index)
    )
    combined["PriceN"] = (
        pd.to_numeric(combined["Price / share"], errors="coerce")
        if "Price / share" in combined
        else pd.Series(float("nan"), index=combined.index)
    )
    combined["TotalN"] = pd.to_numeric(
        combined["Total"].astype("string").str.replace(",", "", regex=False), errors="coerce"
    ).astype(float)
    for source, target in (("Currency conversion fee", "FeeN"), ("Result", "ResultN")):
        raw = combined.get(source, pd.Series(0.0, index=combined.index))
        absent = raw.isna() | raw.astype(str).str.strip().eq("")
        combined[target] = pd.to_numeric(raw, errors="coerce").where(~absent, 0.0)
    return combined.sort_values("Time", kind="stable").reset_index(drop=True)


def _currency(value: object) -> str:
    return "" if value is None or pd.isna(value) else normalized_currency(value)


def _broker_gbp_rate(row: pd.Series, currency: str) -> Decimal | None:
    """Use quote-to-settlement rates only when one side is explicitly GBP/GBX."""
    quoted = _currency(row.get("Currency (Price / share)"))
    settled = _currency(row.get("Currency (Total)"))
    try:
        rate = Decimal(str(row.get("Exchange rate")))
    except InvalidOperation:
        return None
    if not rate.is_finite() or rate <= 0:
        return None
    if settled in {"GBP", "GBX"} and currency == quoted:
        return rate * (100 if settled == "GBX" else 1)
    if quoted in {"GBP", "GBX"} and currency == settled:
        return Decimal(100 if quoted == "GBX" else 1) / rate
    return None


def normalize_transactions_gbp(
    transactions: pd.DataFrame, *, fx_resolver: FxResolver | None = None
) -> pd.DataFrame:
    """Add GBP amounts and evidence without changing native ledger economics.

    Every nonzero amount needs its own declared currency. Missing FX stays
    missing; it never becomes zero or inherits a foreign quote/wallet currency.
    Broker Result is retained as separate reporting evidence. Closed-campaign
    GBP profit is derived from dated GBP cash legs, including their FX effect.
    """
    if {"TotalGBP", "FeeGBP", "ResultGBP", "GbpIssues"} <= set(transactions):
        return transactions
    result = transactions.copy()
    evidence: list[dict[str, Any]] = []
    issues_by_row: list[list[str]] = []
    fields = (
        ("TotalN", "TotalGBP", "Currency (Total)"),
        ("FeeN", "FeeGBP", "Currency (Currency conversion fee)"),
        ("ResultN", "ResultGBP", "Currency (Result)"),
    )
    converted: dict[str, list[float | None]] = {output: [] for _, output, _ in fields}
    for index, row in result.iterrows():
        issues: list[str] = []
        stamp = row.get("Time")
        for native, output, currency_column in fields:
            currency = _currency(row.get(currency_column))
            try:
                amount = Decimal(str(row[native]))
            except (InvalidOperation, KeyError):
                amount = Decimal("NaN")
            if not amount.is_finite():
                converted[output].append(None)
                issues.append(f"{output}: invalid native amount")
                continue
            if amount == 0:
                converted[output].append(0.0)
                continue
            quote = (
                resolve_fx(
                    currency,
                    stamp.to_pydatetime(),
                    resolver=fx_resolver,
                    broker_rate_native_per_gbp=_broker_gbp_rate(row, currency),
                )
                if isinstance(stamp, pd.Timestamp) and not pd.isna(stamp)
                else None
            )
            if quote is None:
                converted[output].append(None)
                issues.append(
                    f"{output}: dated GBP conversion unavailable for {currency or 'missing currency'}"
                )
                continue
            value = quote.to_gbp(amount)
            converted[output].append(float(value))
            evidence.append(
                {
                    "transaction_id": str(row.get("ID") or index),
                    "occurred_at": stamp.isoformat(),
                    "field": native,
                    "native_amount": str(amount),
                    "amount_gbp": str(value),
                    **quote.as_dict(),
                }
            )
        issues_by_row.append(issues)
    for output, values in converted.items():
        result[output] = pd.Series(values, index=result.index, dtype=object)
    result["GbpIssues"] = issues_by_row
    result.attrs["fx_evidence"] = evidence
    return result


def transaction_gbp_issues(transactions: pd.DataFrame) -> list[str]:
    """Net settlement money needed by campaign/cost metrics.

    Total already includes conversion fees. Its GBP value does not depend on
    separately converting the fee or the broker-reported Result breakdown.
    """
    normalized = normalize_transactions_gbp(transactions)
    return list(
        dict.fromkeys(
            issue
            for _, row in normalized.iterrows()
            if is_buy(row.get("Action"))
            or is_sell(row.get("Action"))
            or is_dividend(row.get("Action"))
            or is_capital_return(row.get("Action"))
            for issue in row["GbpIssues"]
            if issue.startswith("TotalGBP:")
        )
    )


def transaction_fee_issues(transactions: pd.DataFrame) -> list[str]:
    """Optional conversion-fee breakdown gaps, separate from net cash coverage."""
    normalized = normalize_transactions_gbp(transactions)
    return list(
        dict.fromkeys(
            issue
            for _, row in normalized.iterrows()
            if is_buy(row.get("Action")) or is_sell(row.get("Action"))
            for issue in row["GbpIssues"]
            if issue.startswith("FeeGBP:")
        )
    )


def transaction_marker_rows(
    account_transactions: Mapping[str, pd.DataFrame],
    known_positions: Iterable[Mapping[str, object]],
    *,
    fx_resolver: FxResolver | None = None,
) -> list[dict[str, Any]]:
    """Aggregate real broker fills into B/S/T markers for researched holdings.

    The marker vocabulary follows the convention used by Chinese broker apps:
    B means buy-only, S means sell-only, and T means both directions occurred
    for the same security on the same UTC trading date. Known position ISINs
    and broker tickers resolve historical aliases; otherwise the immutable
    broker-export ticker is retained so a previously held watchlist security
    can still expose its real fill history.
    """

    ticker_aliases: dict[str, str] = {}
    isin_aliases: dict[str, str] = {}
    chart_currencies: dict[str, set[str]] = defaultdict(set)
    for position in known_positions:
        canonical = _normalized_security_value(position.get("ticker"))
        if not canonical:
            continue
        holding_currency, _ = major_quote_unit(_currency(position.get("price_currency")))
        if holding_currency:
            chart_currencies[canonical].add(holding_currency)
        for value in (position.get("ticker"), position.get("broker_ticker")):
            alias = _normalized_security_value(value)
            if alias:
                ticker_aliases[alias] = canonical
        isin = _normalized_security_value(position.get("isin"))
        if isin:
            isin_aliases[isin] = canonical

    grouped: dict[tuple[str, str, str | None], dict[str, Any]] = {}
    for account, transactions in account_transactions.items():
        for _, row in transactions.iterrows():
            action = row.get("Action")
            side = trade_side(action)
            if side is None:
                continue
            isin = _normalized_security_value(row.get("ISIN"))
            instrument = row.get("Ticker")
            raw_ticker = _normalized_security_value(instrument)
            explicit_listing = broker_listing(str(instrument))
            ticker = (
                isin_aliases.get(isin)
                or (ticker_aliases.get(raw_ticker) if not isin else None)
                or raw_ticker
            )
            if explicit_listing:
                ticker = explicit_listing.split(":", 1)[1]
            if not ticker:
                continue
            timestamp = row.get("Time")
            if not isinstance(timestamp, pd.Timestamp) or pd.isna(timestamp):
                continue
            key = (ticker, timestamp.strftime("%Y-%m-%d"), explicit_listing)
            marker = grouped.setdefault(
                key,
                {
                    "ticker": ticker,
                    "date": key[1],
                    "accounts": set(),
                    "buy_orders": 0,
                    "sell_orders": 0,
                    "buy_quantity": 0.0,
                    "sell_quantity": 0.0,
                    "fills": [],
                },
            )
            marker["accounts"].add(str(account).strip().lower())
            marker[f"{side}_orders"] += 1
            quantity = row.get("Shares")
            quantity_value = abs(float(quantity)) if pd.notna(quantity) else 0.0
            marker[f"{side}_quantity"] += quantity_value
            total = row.get("TotalN")
            currency = _currency(row.get("Currency (Total)")) or None
            price = row.get("PriceN")
            price_currency = _currency(row.get("Currency (Price / share)"))
            for unit in (price_currency, currency):
                if unit:
                    chart_currencies[ticker].add(major_quote_unit(unit)[0])
            rate = pd.to_numeric(row.get("Exchange rate"), errors="coerce")
            marker["fills"].append(
                {
                    "at": timestamp.isoformat(),
                    **({"broker_ticker": str(instrument).strip()} if raw_ticker else {}),
                    "side": side,
                    "account": str(account).strip().lower(),
                    "quantity": quantity_value,
                    "price": float(price) if pd.notna(price) and isfinite(price) else None,
                    "price_currency": price_currency or None,
                    "exchange_rate": float(rate)
                    if pd.notna(rate) and isfinite(rate) and rate > 0
                    else None,
                    "amount": abs(float(total)) if pd.notna(total) and currency else None,
                    "currency": currency,
                }
            )

    rows: list[dict[str, Any]] = []
    for marker in grouped.values():
        has_buys = marker["buy_orders"] > 0
        has_sells = marker["sell_orders"] > 0
        kind = "T" if has_buys and has_sells else "B" if has_buys else "S"
        marker["kind"] = kind
        marker["fills"].sort(key=lambda fill: fill["at"])
        marker["accounts"] = sorted(marker["accounts"])
        marker["buy_quantity"] = round(marker["buy_quantity"], 8)
        marker["sell_quantity"] = round(marker["sell_quantity"], 8)
        fills = marker["fills"]
        currencies = {
            major_quote_unit(f["price_currency"] or "")[0] for f in fills if f["price"] is not None
        }
        basis = next(iter(currencies)) if len(currencies) == 1 else "GBP"
        marker["price_currency"] = basis or None
        for fill in fills:
            record_price_fx(fill, chart_currencies[marker["ticker"]] | {"GBP"}, fx_resolver)
        for side in ("buy", "sell"):
            marker[f"{side}_average_price"] = average_fill_price(fills, side, basis)
        rows.append(marker)
    return sorted(rows, key=lambda row: (row["date"], row["ticker"]))


@dataclass
class Campaign:
    """One campaign whose settlement cash already includes conversion fees.

    Fee conversion is needed only for the optional before-fee breakdown.
    Net cash and P&L remain available when that breakdown cannot be priced.
    """

    ticker: str
    name: str
    start: pd.Timestamp
    buy_orders: int = 0
    sell_orders: int = 0
    buy_settlement_cash: float = 0.0
    buy_fees: float = 0.0
    sell_settlement_cash: float = 0.0
    sell_fees: float = 0.0
    distributions: float = 0.0
    capital_returns: float = 0.0
    corporate_actions: int = 0
    issues: list[str] = field(default_factory=list)
    fee_issues: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return not self.issues

    @property
    def buy_cash_out(self) -> float | None:
        return self.buy_settlement_cash if self.available else None

    @property
    def recovered_cash(self) -> float | None:
        return (
            self.sell_settlement_cash + self.capital_returns + self.distributions
            if self.available
            else None
        )

    @property
    def realized_net(self) -> float | None:
        return (
            self.sell_settlement_cash + self.capital_returns - self.buy_settlement_cash
            if self.available
            else None
        )

    @property
    def fees_available(self) -> bool:
        return not self.fee_issues

    @property
    def gross_buy_cash(self) -> float | None:
        return (
            self.buy_settlement_cash - self.buy_fees
            if self.available and self.fees_available
            else None
        )

    @property
    def gross_sell_cash(self) -> float | None:
        return (
            self.sell_settlement_cash + self.sell_fees
            if self.available and self.fees_available
            else None
        )

    @property
    def gross_result(self) -> float | None:
        return (
            self.realized_net + self.buy_fees + self.sell_fees
            if self.available and self.fees_available
            else None
        )


def _normalized_security_value(value: object) -> str:
    """Return a stable uppercase security identifier component."""

    if value is None or pd.isna(value):
        return ""
    text = str(value).strip().upper()
    return "" if text in {"", "NAN", "<NA>"} else text


def _security_identity(*, isin: object, ticker: object) -> str | None:
    """Resolve a durable security identity, preferring ISIN over ticker."""

    normalized_isin = _normalized_security_value(isin)
    if normalized_isin:
        return f"isin:{normalized_isin}"
    normalized_ticker = _normalized_security_value(ticker)
    if normalized_ticker:
        return f"ticker:{normalized_ticker}"
    return None


def _position_identity(position: dict[str, Any]) -> str | None:
    return _security_identity(
        isin=position.get("isin"),
        ticker=position.get("ticker"),
    )


UNSOURCED_POSITION = "unsourced_negative_position"


def _share_history(transactions: pd.DataFrame) -> pd.DataFrame:
    rows = transactions.sort_values("Time", kind="stable")
    identities = []
    balances = []
    positions: dict[str, Decimal] = defaultdict(Decimal)
    for row in rows.itertuples(index=False):
        identity = _security_identity(isin=getattr(row, "ISIN", None), ticker=row.Ticker)
        identities.append(identity)
        if identity and pd.notna(row.Shares):
            if is_buy(row.Action) or is_stock_split_open(row.Action):
                positions[identity] += Decimal(str(row.Shares))
            elif is_sell(row.Action) or is_stock_split_close(row.Action):
                positions[identity] -= Decimal(str(row.Shares))
        balances.append(float(positions[identity]) if identity else 0.0)
    return rows.assign(SecurityIdentity=identities, ShareBalance=balances)


def unsourced_positions(transactions: pd.DataFrame) -> dict[str, pd.Timestamp]:
    if transactions.empty or not {"Action", "Shares", "Ticker", "Time"} <= set(transactions):
        return {}
    rows = _share_history(transactions)
    negative = rows[rows["ShareBalance"] < -1e-7]
    return negative.groupby("SecurityIdentity")["Time"].first().to_dict()


def _reconstruct_campaigns_by_identity(
    transactions: pd.DataFrame,
) -> tuple[list[dict[str, Any]], dict[str, tuple[Campaign, float]]]:
    closed: list[dict[str, Any]] = []
    opened: dict[str, tuple[Campaign, float]] = {}
    security_rows = _share_history(normalize_transactions_gbp(transactions))
    for identity, group in security_rows.groupby("SecurityIdentity", sort=False):
        current: Campaign | None = None
        unsourced = False
        for _, row in group.iterrows():
            action = str(row["Action"])
            position = row["ShareBalance"]
            if position < -1e-7 and not unsourced:
                unsourced = True
                if current is not None:
                    current.issues.append(UNSOURCED_POSITION)
            row_ticker = _normalized_security_value(row.get("Ticker"))
            row_name = str(row.get("Name") or "").strip()
            if current is not None:
                if row_ticker:
                    current.ticker = row_ticker
                if row_name:
                    current.name = row_name
            if is_stock_split_close(action) or is_stock_split_open(action):
                if current is not None:
                    current.corporate_actions += 1
                continue
            if is_buy(action):
                if current is None:
                    current = Campaign(
                        ticker=row_ticker or str(identity),
                        name=row_name or row_ticker or str(identity),
                        start=row["Time"],
                        issues=[UNSOURCED_POSITION] if unsourced else [],
                    )
                current.buy_orders += 1
                for column, target in (("TotalGBP", "buy_settlement_cash"), ("FeeGBP", "buy_fees")):
                    if row[column] is None:
                        issues = current.issues if column == "TotalGBP" else current.fee_issues
                        issues.extend(
                            issue for issue in row["GbpIssues"] if issue.startswith(column + ":")
                        )
                    else:
                        setattr(current, target, getattr(current, target) + float(row[column]))
                continue
            if is_sell(action):
                if current is None:
                    continue
                current.sell_orders += 1
                for column, target in (
                    ("TotalGBP", "sell_settlement_cash"),
                    ("FeeGBP", "sell_fees"),
                ):
                    if row[column] is None:
                        issues = current.issues if column == "TotalGBP" else current.fee_issues
                        issues.extend(
                            issue for issue in row["GbpIssues"] if issue.startswith(column + ":")
                        )
                    else:
                        setattr(current, target, getattr(current, target) + float(row[column]))
                if position <= 1e-7:
                    closed.append(
                        {
                            "Ticker": current.ticker,
                            "Name": current.name,
                            "Start": current.start,
                            "End": row["Time"],
                            "DurationDays": (row["Time"] - current.start).total_seconds() / 86400,
                            "BuyOrders": current.buy_orders,
                            "SellOrders": current.sell_orders,
                            "BuyNotional": current.gross_buy_cash,
                            "SellNotional": current.gross_sell_cash,
                            "GrossResult": current.gross_result,
                            "Fees": current.buy_fees + current.sell_fees
                            if current.fees_available
                            else None,
                            "CapitalReturnedGBP": current.capital_returns
                            if current.available
                            else None,
                            "NetResult": current.realized_net if current.available else None,
                            "status": "available" if current.available else "unavailable",
                            "unavailable_reason": "; ".join(dict.fromkeys(current.issues)) or None,
                            "fee_status": "available" if current.fees_available else "unavailable",
                            "fee_unavailable_reason": "fee_breakdown_unavailable"
                            if current.fee_issues
                            else None,
                            "CorporateActions": current.corporate_actions,
                        }
                    )
                    current = None
                continue
            if current is not None and (is_dividend(action) or is_capital_return(action)):
                if row["TotalGBP"] is None:
                    current.issues.extend(
                        issue for issue in row["GbpIssues"] if issue.startswith("TotalGBP:")
                    )
                elif is_capital_return(action):
                    current.capital_returns += float(row["TotalGBP"])
                else:
                    current.distributions += float(row["TotalGBP"])
        if current is not None and (position > 1e-7 or not unsourced):
            opened[str(identity)] = (current, position)
    return closed, opened


def reconstruct_campaigns(
    transactions: pd.DataFrame,
) -> tuple[list[dict[str, Any]], dict[str, tuple[Campaign, float]]]:
    """Reconstruct campaigns while preserving ticker-keyed public output.

    Campaign continuity is resolved by ISIN when the broker export provides
    one, so ticker renames do not split one economic position. The open-campaign
    mapping remains keyed by the latest ticker for backward compatibility.
    """

    closed, opened_by_identity = _reconstruct_campaigns_by_identity(transactions)
    opened_by_ticker: dict[str, tuple[Campaign, float]] = {}
    for campaign, quantity in opened_by_identity.values():
        if campaign.ticker in opened_by_ticker:
            raise ValueError(f"ambiguous open campaigns for ticker {campaign.ticker}")
        opened_by_ticker[campaign.ticker] = (campaign, quantity)
    return closed, opened_by_ticker


def _open_campaign_entry_for_position(
    opened: dict[str, tuple[Campaign, float]],
    position: dict[str, Any],
) -> tuple[str, Campaign, float]:
    """Find an open campaign and its durable identity for one position."""

    identity = _position_identity(position)
    if identity is not None and identity in opened:
        campaign, quantity = opened[identity]
        return identity, campaign, quantity

    ticker = _normalized_security_value(position.get("ticker"))
    ticker_matches = [
        (key, value)
        for key, value in opened.items()
        if _normalized_security_value(value[0].ticker) == ticker
    ]
    if len(ticker_matches) == 1:
        matched_identity, (campaign, quantity) = ticker_matches[0]
        return matched_identity, campaign, quantity
    if len(ticker_matches) > 1:
        raise ValueError(f"ambiguous open campaigns for ticker {ticker}")
    raise KeyError(identity or f"ticker:{ticker}")


def closed_campaign_statistics(closed: Sequence[Mapping[str, Any]]) -> dict[str, float | None]:
    values = [float(row["NetResult"]) for row in closed]
    wins = [value for value in values if value > 0]
    losses = [value for value in values if value < 0]
    gross_wins = sum(wins)
    gross_losses = -sum(losses)
    return {
        "win_rate": sum(value > 0 for value in values) / len(values) if values else None,
        "avg_win": sum(wins) / len(wins) if wins else None,
        "avg_loss": sum(losses) / len(losses) if losses else None,
        "payoff": sum(wins) / len(wins) / (-sum(losses) / len(losses)) if wins and losses else None,
        "profit_factor": gross_wins / gross_losses if gross_losses else None,
        "expectancy": sum(values) / len(values) if values else None,
    }


def summarize_campaigns(
    closed: list[dict[str, Any]],
    transactions: pd.DataFrame,
) -> dict[str, Any]:
    """Summarize realized campaign quality without exposing NaN values."""

    normalized = normalize_transactions_gbp(transactions)
    issues = transaction_gbp_issues(normalized)
    if unsourced_positions(normalized):
        issues.append(UNSOURCED_POSITION)
    issues.extend(
        str(row["unavailable_reason"]) for row in closed if row.get("status") == "unavailable"
    )
    fee_issues = transaction_fee_issues(normalized)
    fee_issues.extend(
        "fee_breakdown_unavailable" for row in closed if row.get("fee_status") == "unavailable"
    )
    fee_coverage = {
        "fee_status": "unavailable" if fee_issues else "available",
        "fee_unavailable_reason": "fee_breakdown_unavailable" if fee_issues else None,
    }
    if issues:
        return {
            **fee_coverage,
            "status": "unavailable",
            "unavailable_reason": "; ".join(dict.fromkeys(issues)),
            "closed_campaigns": len(closed),
            **dict.fromkeys(
                (
                    "win_rate",
                    "avg_win",
                    "avg_loss",
                    "payoff",
                    "profit_factor",
                    "expectancy",
                    "turnover",
                )
            ),
            "best": [],
            "worst": [],
        }
    return {
        **fee_coverage,
        "status": "available",
        "unavailable_reason": None,
        "closed_campaigns": len(closed),
        **closed_campaign_statistics(closed),
        "turnover": sum(
            abs(float(row["TotalGBP"]))
            for _, row in normalized.iterrows()
            if is_buy(row.get("Action")) or is_sell(row.get("Action"))
        ),
        "best": [
            _json_safe(row)
            for row in sorted(
                closed,
                key=lambda row: float(row.get("NetResult") or 0.0),
                reverse=True,
            )[:5]
        ],
        "worst": [
            _json_safe(row)
            for row in sorted(
                closed,
                key=lambda row: float(row.get("NetResult") or 0.0),
            )[:5]
        ],
    }


def policy_metrics(
    transactions_by_account: dict[str, pd.DataFrame],
) -> dict[str, Any]:
    """Build the dashboard-compatible Invest/ISA policy artifact."""

    summaries: dict[str, dict[str, Any]] = {}
    closed_by_account: dict[str, list[dict[str, Any]]] = {}
    for account_code, transactions in transactions_by_account.items():
        closed, _ = reconstruct_campaigns(transactions)
        closed_by_account[account_code] = closed
        summaries[account_code] = summarize_campaigns(closed, transactions)
    isa = summaries.get("B", {})
    isa_rows = closed_by_account.get("B", [])
    return {
        "schema_version": 2,
        "accounts": summaries,
        "a_campaign": summaries.get("A", {}),
        "b_policy": [
            {
                "Bucket": "All ISA trades",
                "sell_orders": len(isa_rows),
                "realized_net": sum(float(row["NetResult"]) for row in isa_rows)
                if isa.get("status") == "available"
                else None,
                "gross_turnover": isa.get("turnover"),
                "status": isa.get("status", "unavailable"),
                "unavailable_reason": isa.get("unavailable_reason"),
                "q90_compliance": None,
            }
        ],
        "method": (
            "Campaigns are reconstructed from deduplicated official Trading 212 "
            "exports; stock split close/open legs remain in one campaign."
        ),
    }


def diluted_cost_rows(
    account_code: str,
    transactions: pd.DataFrame,
    positions: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Calculate the negative-capable cash basis for current holdings."""

    _, opened = _reconstruct_campaigns_by_identity(transactions)
    rows: list[dict[str, Any]] = []
    for position in positions:
        ticker = str(position.get("ticker") or "")
        try:
            _, campaign, ledger_quantity = _open_campaign_entry_for_position(opened, position)
        except KeyError:
            raise ValueError(f"{account_code}/{ticker}: no open campaign found") from None
        quantity = float(position.get("quantity") or 0.0)
        if abs(ledger_quantity - quantity) > 1e-6:
            raise ValueError(
                f"{account_code}/{ticker}: ledger quantity {ledger_quantity} "
                f"!= broker quantity {quantity}"
            )
        diluted = campaign.buy_cash_out - campaign.recovered_cash if campaign.available else None
        rows.append(
            {
                "account": account_code,
                "ticker": ticker,
                "name": str(position.get("name") or campaign.name),
                "quantity": quantity,
                "status": "available" if campaign.available else "unavailable",
                "unavailable_reason": "; ".join(dict.fromkeys(campaign.issues)) or None,
                "diluted_cost_gbp": diluted,
                "diluted_cost_per_share_gbp": (
                    diluted / quantity if diluted is not None and quantity > 1e-7 else None
                ),
                "net_buy_cash_out_gbp": campaign.buy_cash_out if campaign.available else None,
                "recovered_cash_gbp": campaign.recovered_cash if campaign.available else None,
                "capital_recovery_ratio": (
                    campaign.recovered_cash / campaign.buy_cash_out
                    if campaign.available and campaign.buy_cash_out
                    else None
                ),
            }
        )
    return rows


def capital_recovery_rows(
    account_code: str,
    transactions: pd.DataFrame,
    positions: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Calculate recovery metrics and explicit ledger/holding checks."""

    _, opened = _reconstruct_campaigns_by_identity(transactions)
    holdings = list(positions)
    ledger_identities = set(opened)
    broker_identities: set[str] = set()
    for position in holdings:
        try:
            identity, _, _ = _open_campaign_entry_for_position(opened, position)
        except KeyError:
            identity = _position_identity(position)
        if identity is not None:
            broker_identities.add(identity)
    checks: list[dict[str, Any]] = [
        {
            "account": account_code,
            "check": "open_security_set",
            "actual": sorted(ledger_identities),
            "expected": sorted(broker_identities),
            "difference": sorted(ledger_identities ^ broker_identities),
            "status": "OK" if ledger_identities == broker_identities else "FAIL",
        }
    ]
    rows: list[dict[str, Any]] = []
    for position in holdings:
        ticker = str(position.get("ticker") or "")
        try:
            _, campaign, ledger_quantity = _open_campaign_entry_for_position(opened, position)
        except KeyError:
            raise ValueError(f"{account_code}/{ticker}: no open campaign found") from None
        quantity = float(position.get("quantity") or 0.0)
        checks.append(
            {
                "account": account_code,
                "check": f"quantity_{ticker}",
                "actual": ledger_quantity,
                "expected": quantity,
                "difference": ledger_quantity - quantity,
                "status": ("OK" if abs(ledger_quantity - quantity) <= 1e-6 else "FAIL"),
            }
        )
        value = float(position.get("current_value_gbp") or 0.0)
        recovered = campaign.recovered_cash if campaign.available else None
        gap = max(campaign.buy_cash_out - recovered, 0.0) if recovered is not None else None
        rows.append(
            {
                "Account": account_code,
                "Ticker": ticker,
                "Name": str(position.get("name") or campaign.name),
                "Quantity": quantity,
                "PriceGBP": value / quantity if quantity > 1e-7 else 0.0,
                "MarketValueGBP": value,
                "BuyOrders": campaign.buy_orders,
                "SellOrders": campaign.sell_orders,
                "status": "available" if campaign.available else "unavailable",
                "unavailable_reason": "; ".join(dict.fromkeys(campaign.issues)) or None,
                "NetBuyCashOutGBP": campaign.buy_cash_out if campaign.available else None,
                "NetSellCashInGBP": campaign.sell_settlement_cash if campaign.available else None,
                "CapitalReturnedGBP": campaign.capital_returns if campaign.available else None,
                "DistributionsGBP": campaign.distributions if campaign.available else None,
                "RecoveredCashGBP": recovered,
                "CapitalRecoveryRatio": (
                    recovered / campaign.buy_cash_out
                    if campaign.available and campaign.buy_cash_out
                    else None
                ),
                "CapitalGapGBP": gap,
                "RecoveryBreakevenPriceGBP": (
                    gap / quantity if gap is not None and quantity > 1e-7 else None
                ),
                "EconomicPnLGBP": recovered + value - campaign.buy_cash_out
                if recovered is not None
                else None,
                "EconomicReturnOnCash": (
                    (recovered + value - campaign.buy_cash_out) / campaign.buy_cash_out
                    if campaign.available and campaign.buy_cash_out
                    else None
                ),
                "CapitalRecoveryStatus": (
                    "持仓来源不足"
                    if UNSOURCED_POSITION in campaign.issues
                    else "汇率证据不足"
                    if not campaign.available
                    else "本金已收回（现金回收口径）"
                    if gap <= 0.01
                    else "接近收回（≥90%）"
                    if recovered / campaign.buy_cash_out >= 0.9
                    else "部分回收"
                ),
                "CorporateActions": campaign.corporate_actions,
            }
        )
    return rows, checks


__all__ = [
    "Campaign",
    "capital_recovery_rows",
    "diluted_cost_rows",
    "is_buy",
    "is_dividend",
    "is_sell",
    "is_stock_split_close",
    "is_stock_split_open",
    "load_transactions",
    "normalize_transactions_gbp",
    "policy_metrics",
    "reconstruct_campaigns",
    "summarize_campaigns",
    "transaction_fee_issues",
    "transaction_gbp_issues",
    "transaction_marker_rows",
]
