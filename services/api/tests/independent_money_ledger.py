"""Independent plain-Python Decimal money ledger for financial counterexamples.

This module intentionally imports only the Python standard library so expected
cash, positions, external flows, realized P&L, NAV, and TWR never share any
calculation code with ``trading_max`` or ``services.api.trading_max_api``.
"""

from __future__ import annotations

import csv
import hashlib
import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")

EXTERNAL_FLOW_ACTIONS = frozenset(
    {
        "deposit",
        "withdrawal",
        "card debit",
        "spending cashback",
    }
)
CASH_INCOME_ACTIONS = frozenset(
    {
        "dividend (dividend)",
        "dividend (ordinary)",
        "dividend (dividends paid by us corporations)",
        "dividend (dividends paid by foreign corporations)",
        "interest on cash",
        "lending interest",
    }
)
CAPITAL_RETURN_ACTIONS = frozenset({"dividend (return of capital)"})
CASH_ADJUSTMENT_ACTIONS = frozenset({"adr fee", "currency conversion", "dividend adjustment"})
SECURITY_DISPLAY_ONLY_COLUMNS = frozenset({"Name"})
NUMERIC_EXPORT_COLUMNS = frozenset(
    {
        "No. of shares",
        "Price / share",
        "Exchange rate",
        "Result",
        "Total",
        "Currency conversion fee",
    }
)
NUMERIC_CFD_COLUMNS = frozenset(
    {
        "Units",
        "Average price (instrument currency)",
        "Close price (instrument currency)",
        "Executed price (instrument currency)",
        "Exchange rate",
        "Result (account currency)",
        "FX fee (account currency)",
        "Result after FX fee (account currency)",
        "Overnight interest (account currency)",
        "Dividend adjustment (account currency)",
        "Total result (account currency)",
        "Amount (account currency)",
        "Amount gross (account currency)",
        "Withholding tax (account currency)",
        "Amount net (account currency)",
    }
)


def _parse_decimal(raw: object) -> Decimal | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal value {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"non-finite decimal value {raw!r}")
    return value


def _canonical_decimal(value: Decimal) -> Decimal:
    # Adding Decimal(0) canonicalizes -0 to 0 while keeping Decimal's exact
    # value-based equality and hash (Decimal("10") == Decimal("10.00")).
    return value + ZERO


def _canonical_decimal_str(value: Decimal) -> str:
    normalized = _canonical_decimal(value).normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _normalize_currency(raw: object) -> str:
    text = str(raw or "").strip()
    if text in {"GBp", "GBX"}:
        return "GBX"
    return text.upper()


def _parse_utc_timestamp(raw: object) -> datetime:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("missing timestamp")
    normalized = text.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _security_identity(isin: object, ticker: object) -> str | None:
    norm_isin = str(isin or "").strip().upper()
    if norm_isin:
        return f"isin:{norm_isin}"
    norm_ticker = str(ticker or "").strip().upper()
    if norm_ticker:
        return f"ticker:{norm_ticker}"
    return None


def _business_dates(start_day: date, end_day: date, extra_dates: Sequence[date] = ()) -> list[date]:
    days: set[date] = {d for d in extra_dates if start_day <= d <= end_day}
    cursor = start_day
    while cursor <= end_day:
        if cursor.weekday() < 5:
            days.add(cursor)
        cursor += timedelta(days=1)
    days.add(end_day)
    return sorted(days)


def _rollback_weekday(day: date) -> date:
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def resolve_point_in_time_fx(
    currency: str,
    target_day: date,
    fx_rates_per_gbp: Mapping[str, Mapping[date, Decimal]],
    *,
    max_age_days: int = 7,
) -> Decimal | None:
    """Resolve foreign units per GBP using ONLY observations at or before target_day."""
    code = _normalize_currency(currency)
    if code == "GBP":
        return ONE
    if code == "GBX":
        return HUNDRED
    series = fx_rates_per_gbp.get(code)
    if not series:
        return None
    eligible = [
        day
        for day, rate in series.items()
        if day <= target_day and (target_day - day).days <= max_age_days and rate > ZERO
    ]
    if not eligible:
        return None
    return series[max(eligible)]


def resolve_point_in_time_price(
    identity: str,
    ticker: str,
    target_day: date,
    prices_native: Mapping[str, Mapping[date, Decimal]],
) -> Decimal | None:
    """Resolve native price using ONLY observations at or before target_day."""
    series = prices_native.get(identity) or prices_native.get(ticker)
    if not series:
        return None
    eligible = [day for day, price in series.items() if day <= target_day and price > ZERO]
    if not eligible:
        return None
    return series[max(eligible)]


def _normalize_export_row_for_key(
    row: Mapping[str, str],
    *,
    numeric_cols: frozenset[str],
    ignored_cols: frozenset[str] = frozenset(),
) -> tuple[tuple[str, str], ...]:
    items: list[tuple[str, str]] = []
    for key, raw_val in row.items():
        if key in ignored_cols:
            continue
        val = (raw_val or "").strip()
        if not val:
            continue
        if key in numeric_cols:
            parsed = _parse_decimal(val)
            val = _canonical_decimal_str(parsed) if parsed is not None else val
        items.append((key, val))
    return tuple(sorted(items))


def _deduplicate_invest_exports(csv_texts: Sequence[str]) -> tuple[list[dict[str, str]], int]:
    """Deduplicate overlapping Invest/ISA CSV exports without losing genuine multiplicity."""
    by_id: dict[str, tuple[dict[str, str], tuple[tuple[str, str], ...]]] = {}
    unkeyed_rows_by_sig: dict[tuple[tuple[str, str], ...], list[dict[str, str]]] = {}
    same_file_duplicates = 0

    for text in csv_texts:
        reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
        if reader.fieldnames is None:
            raise ValueError("Invest/ISA export has no CSV header")
        file_unkeyed: dict[tuple[tuple[str, str], ...], list[dict[str, str]]] = {}
        for raw_row in reader:
            row = {str(k): (v or "") for k, v in raw_row.items() if k is not None}
            if not any(v.strip() for v in row.values()):
                continue
            row_id = row.get("ID", "").strip()
            has_security = _security_identity(row.get("ISIN"), row.get("Ticker")) is not None
            # Only ignore security display Name on identified security rows;
            # cash/card rows keep Merchant name, Merchant category, and Name.
            ignored = SECURITY_DISPLAY_ONLY_COLUMNS if has_security else frozenset()
            economic = _normalize_export_row_for_key(
                row,
                numeric_cols=NUMERIC_EXPORT_COLUMNS,
                ignored_cols=ignored,
            )
            if row_id:
                existing = by_id.get(row_id)
                if existing is not None and existing[1] != economic:
                    raise ValueError(f"conflicting rows for transaction ID {row_id}")
                by_id[row_id] = (row, economic)
            else:
                file_unkeyed.setdefault(economic, []).append(row)
        for sig, rows in file_unkeyed.items():
            if len(rows) > 1:
                same_file_duplicates += len(rows) - 1
            existing_list = unkeyed_rows_by_sig.get(sig, [])
            if len(rows) > len(existing_list):
                unkeyed_rows_by_sig[sig] = rows

    merged = [entry[0] for entry in by_id.values()]
    for rows in unkeyed_rows_by_sig.values():
        merged.extend(rows)
    merged.sort(key=lambda r: (_parse_utc_timestamp(r["Time (UTC)"]), r.get("ID", "").strip()))
    return merged, same_file_duplicates


@dataclass(frozen=True)
class DailyValuation:
    date: date
    cash_gbp: Decimal | None
    market_value_gbp: Decimal | None
    nav_gbp: Decimal | None
    external_flow_gbp: Decimal | None
    weighted_external_flow_gbp: Decimal | None
    daily_return: Decimal | None
    twr_wealth: Decimal | None
    performance_eligible: bool
    cash_available: bool = True
    market_value_available: bool = True


@dataclass(frozen=True)
class CampaignSummary:
    identity: str
    ticker: str
    buy_cash_gbp: Decimal
    sell_cash_gbp: Decimal
    distributions_gbp: Decimal
    capital_returns_gbp: Decimal
    realized_net_gbp: Decimal | None
    oversold: bool


@dataclass(frozen=True)
class AccountLedgerExpectation:
    cash_by_currency: dict[str, Decimal]
    cash_gbp: Decimal | None
    positions: dict[str, Decimal]
    market_value_gbp: Decimal | None
    nav_gbp: Decimal | None
    external_flow_gbp: Decimal | None
    twr: Decimal | None
    daily: list[DailyValuation]
    closed_campaigns: list[CampaignSummary]
    open_cost_basis_gbp: dict[str, Decimal]
    open_realized_price_pnl_gbp: Decimal | None
    realized_net_gbp: Decimal | None
    capital_return_gbp: Decimal
    performance_eligible: bool
    has_unsourced_negative_position: bool
    negative_position_events: list[tuple[datetime, str, Decimal]]
    unmapped_actions: list[str]
    missing_fx_events: list[tuple[datetime, str]]
    missing_price_events: list[tuple[date, str]]
    same_file_unkeyed_duplicates: int


@dataclass
class _OpenCampaign:
    identity: str
    ticker: str
    shares: Decimal = ZERO
    buy_cash_gbp: Decimal = ZERO
    sell_cash_gbp: Decimal = ZERO
    remaining_cost_gbp: Decimal = ZERO
    realized_price_pnl_gbp: Decimal = ZERO
    distributions_gbp: Decimal = ZERO
    capital_returns_gbp: Decimal = ZERO
    oversold: bool = False
    fx_missing: bool = False


def _convert_row_total_to_gbp(
    row: Mapping[str, str],
    occurred_at: datetime,
    amount: Decimal,
    fx_rates_per_gbp: Mapping[str, Mapping[date, Decimal]],
    *,
    max_fx_age_days: int,
) -> tuple[str, Decimal | None]:
    currency = _normalize_currency(row.get("Currency (Total)") or "GBP") or "GBP"
    if amount == ZERO:
        return currency, ZERO
    if currency == "GBP":
        return currency, amount
    if currency == "GBX":
        return currency, amount / HUNDRED
    quote_ccy = _normalize_currency(row.get("Currency (Price / share)"))
    settled_rate = _parse_decimal(row.get("Exchange rate"))
    if (
        quote_ccy in {"GBP", "GBX"}
        and settled_rate is not None
        and settled_rate > ZERO
        and currency != quote_ccy
    ):
        # Trading 212 reports Exchange rate as Currency (Price / share) units
        # per 1 unit of Currency (Total). Convert quote unit directly to GBP.
        quote_unit_in_gbp = Decimal("0.01") if quote_ccy == "GBX" else ONE
        gbp_per_settlement_unit = settled_rate * quote_unit_in_gbp
        return currency, amount * gbp_per_settlement_unit
    rate = resolve_point_in_time_fx(
        currency,
        occurred_at.date(),
        fx_rates_per_gbp,
        max_age_days=max_fx_age_days,
    )
    if rate is None:
        return currency, None
    return currency, amount / rate


def _event_weight(
    occurred_at: datetime, interval_start: datetime, interval_end: datetime
) -> Decimal:
    duration = (interval_end - interval_start).total_seconds()
    if duration <= 0:
        return ZERO
    raw = (interval_end - occurred_at).total_seconds() / duration
    clamped = max(0.0, min(1.0, raw))
    return Decimal(str(clamped))


def replay_invest_or_isa_csv(
    csv_texts: Sequence[str],
    *,
    as_of: datetime,
    prices_native: Mapping[str, Mapping[date, Decimal]] = (),  # type: ignore[assignment]
    price_currencies: Mapping[str, str] = (),  # type: ignore[assignment]
    fx_rates_per_gbp: Mapping[str, Mapping[date, Decimal]] = (),  # type: ignore[assignment]
    max_fx_age_days: int = 7,
    extra_valuation_dates: Sequence[date] = (),
) -> AccountLedgerExpectation:
    """Independently compute exact cash, positions, campaigns, NAV and TWR from CSV rows."""
    as_of_utc = as_of.astimezone(UTC) if as_of.tzinfo else as_of.replace(tzinfo=UTC)
    rows, same_file_dups = _deduplicate_invest_exports(csv_texts)
    if not rows:
        raise ValueError("no transactions in CSV")

    prices_map = dict(prices_native)
    currencies_map = {k: _normalize_currency(v) for k, v in dict(price_currencies).items()}
    fx_map = dict(fx_rates_per_gbp)

    parsed_events: list[dict[str, object]] = []
    for row in rows:
        occurred_at = _parse_utc_timestamp(row.get("Time (UTC)"))
        if occurred_at > as_of_utc:
            raise ValueError(
                f"event {occurred_at.isoformat()} occurs after as_of {as_of_utc.isoformat()}"
            )
        action_raw = str(row.get("Action") or "").strip()
        action = action_raw.lower()
        shares = _parse_decimal(row.get("No. of shares"))
        total = _parse_decimal(row.get("Total"))
        if total is None:
            raise ValueError(f"missing Total for action {action_raw!r}")
        identity = _security_identity(row.get("ISIN"), row.get("Ticker"))
        ticker = str(row.get("Ticker") or "").strip().upper()
        currency, total_gbp = _convert_row_total_to_gbp(
            row, occurred_at, total, fx_map, max_fx_age_days=max_fx_age_days
        )
        parsed_events.append(
            {
                "occurred_at": occurred_at,
                "business_date": _rollback_weekday(occurred_at.date()),
                "action_raw": action_raw,
                "action": action,
                "shares": shares,
                "total": total,
                "total_gbp": total_gbp,
                "currency": currency,
                "identity": identity,
                "ticker": ticker,
            }
        )

    start_day = min(ev["business_date"] for ev in parsed_events)  # type: ignore[type-var]
    end_day = as_of_utc.date()
    days = _business_dates(start_day, end_day, extra_dates=extra_valuation_dates)
    valuation_times = [
        as_of_utc if d == end_day else datetime.combine(d, time(23, 59, 59, 999999), tzinfo=UTC)
        for d in days
    ]

    cash_by_currency: dict[str, Decimal] = {}
    positions: dict[str, Decimal] = {}
    tickers_by_identity: dict[str, str] = {}
    negative_events: list[tuple[datetime, str, Decimal]] = []
    unmapped_actions: list[str] = []
    missing_fx_events: list[tuple[datetime, str]] = []
    missing_price_events: list[tuple[date, str]] = []
    campaigns_open: dict[str, _OpenCampaign] = {}
    closed_campaigns: list[CampaignSummary] = []
    capital_return_gbp = ZERO
    total_external_flow_gbp = ZERO
    any_external_fx_missing = False

    # Chronological state machine across days with interval-level anomaly isolation
    ev_idx = 0
    daily_snapshots: list[dict[str, object]] = []

    for day_idx, day in enumerate(days):
        val_time = valuation_times[day_idx]
        interval_start = (
            valuation_times[day_idx - 1]
            if day_idx > 0
            else datetime.combine(days[0], time.min, tzinfo=UTC)
        )
        day_external_flow = ZERO
        day_weighted_flow = ZERO
        day_unmapped_action = False
        day_missing_event_fx = False
        day_external_fx_missing = False
        day_negative_event = False

        while ev_idx < len(parsed_events) and parsed_events[ev_idx]["occurred_at"] <= val_time:  # type: ignore[operator]
            ev = parsed_events[ev_idx]
            ev_idx += 1
            occurred_at: datetime = ev["occurred_at"]  # type: ignore[assignment]
            action: str = ev["action"]  # type: ignore[assignment]
            action_raw: str = ev["action_raw"]  # type: ignore[assignment]
            shares: Decimal | None = ev["shares"]  # type: ignore[assignment]
            total: Decimal = ev["total"]  # type: ignore[assignment]
            total_gbp: Decimal | None = ev["total_gbp"]  # type: ignore[assignment]
            currency: str = ev["currency"]  # type: ignore[assignment]
            identity: str | None = ev["identity"]  # type: ignore[assignment]
            ticker: str = ev["ticker"]  # type: ignore[assignment]

            if identity and ticker:
                tickers_by_identity[identity] = ticker

            is_buy_act = "buy" in action
            is_sell_act = "sell" in action
            is_split_open = action == "stock split open"
            is_split_close = action == "stock split close"
            is_external = action in EXTERNAL_FLOW_ACTIONS
            is_income = action in CASH_INCOME_ACTIONS
            is_cap_return = action in CAPITAL_RETURN_ACTIONS
            is_adj = action in CASH_ADJUSTMENT_ACTIONS

            # Cash impact
            if is_buy_act:
                cash_delta = -total
            elif is_split_open or is_split_close:
                cash_delta = ZERO
                if total != ZERO:
                    day_unmapped_action = True
                    unmapped_actions.append(f"{action_raw}:non_zero_cash")
            else:
                cash_delta = total

            cash_by_currency[currency] = cash_by_currency.get(currency, ZERO) + cash_delta

            if total_gbp is None and total != ZERO:
                day_missing_event_fx = True
                missing_fx_events.append((occurred_at, currency))

            if is_external:
                if total_gbp is None:
                    day_external_fx_missing = True
                    any_external_fx_missing = True
                else:
                    total_external_flow_gbp += total_gbp
                    day_external_flow += total_gbp
                    day_weighted_flow += total_gbp * _event_weight(
                        occurred_at, interval_start, val_time
                    )

            # Share & campaign tracking
            if not (
                is_buy_act
                or is_sell_act
                or is_split_open
                or is_split_close
                or is_external
                or is_income
                or is_cap_return
                or is_adj
            ):
                day_unmapped_action = True
                unmapped_actions.append(action_raw)

            if identity is not None and shares is not None and shares != ZERO:
                if is_buy_act or is_split_open:
                    qty_delta = shares
                elif is_sell_act or is_split_close:
                    qty_delta = -shares
                elif is_income or is_cap_return or is_adj:
                    # Dividend / capital return rows in T212 carry held share count
                    qty_delta = ZERO
                else:
                    qty_delta = ZERO

                if qty_delta != ZERO:
                    new_qty = positions.get(identity, ZERO) + qty_delta
                    if abs(new_qty) <= Decimal("1e-9"):
                        new_qty = ZERO
                    positions[identity] = new_qty
                    if new_qty < ZERO:
                        day_negative_event = True
                        negative_events.append((occurred_at, identity, new_qty))

                    camp = campaigns_open.get(identity)
                    if is_buy_act:
                        if camp is None:
                            camp = _OpenCampaign(identity=identity, ticker=ticker or identity)
                            campaigns_open[identity] = camp
                        camp.shares += shares
                        if total_gbp is None:
                            camp.fx_missing = True
                        else:
                            camp.buy_cash_gbp += total_gbp
                            camp.remaining_cost_gbp += total_gbp
                    elif is_sell_act:
                        if camp is None:
                            camp = _OpenCampaign(
                                identity=identity,
                                ticker=ticker or identity,
                                oversold=True,
                            )
                            campaigns_open[identity] = camp
                        if (
                            not camp.oversold
                            and not camp.fx_missing
                            and total_gbp is not None
                            and camp.shares >= shares
                            and camp.shares > ZERO
                        ):
                            sold_cost = camp.remaining_cost_gbp * (shares / camp.shares)
                            camp.remaining_cost_gbp -= sold_cost
                            camp.realized_price_pnl_gbp += total_gbp - sold_cost
                        camp.shares -= shares
                        if camp.shares < ZERO:
                            camp.oversold = True
                        if total_gbp is None:
                            camp.fx_missing = True
                        else:
                            camp.sell_cash_gbp += total_gbp
                        if camp.shares <= ZERO:
                            realized = (
                                None
                                if (camp.oversold or camp.fx_missing)
                                else (
                                    camp.sell_cash_gbp
                                    + camp.capital_returns_gbp
                                    - camp.buy_cash_gbp
                                )
                            )
                            closed_campaigns.append(
                                CampaignSummary(
                                    identity=camp.identity,
                                    ticker=camp.ticker,
                                    buy_cash_gbp=camp.buy_cash_gbp,
                                    sell_cash_gbp=camp.sell_cash_gbp,
                                    distributions_gbp=camp.distributions_gbp,
                                    capital_returns_gbp=camp.capital_returns_gbp,
                                    realized_net_gbp=realized,
                                    oversold=camp.oversold,
                                )
                            )
                            del campaigns_open[identity]
                    elif is_split_open and camp is not None:
                        camp.shares += shares
                    elif is_split_close and camp is not None:
                        camp.shares -= shares
                        if camp.shares <= ZERO:
                            del campaigns_open[identity]

            if identity is not None and (is_income or is_cap_return):
                camp = campaigns_open.get(identity)
                if is_cap_return and total_gbp is not None:
                    capital_return_gbp += total_gbp
                if camp is not None and total_gbp is not None:
                    if is_cap_return:
                        camp.capital_returns_gbp += total_gbp
                        camp.remaining_cost_gbp -= total_gbp
                    else:
                        camp.distributions_gbp += total_gbp
            elif is_cap_return and total_gbp is not None:
                capital_return_gbp += total_gbp

        # Value cash and open positions independently at end of day
        day_cash_total = ZERO
        day_cash_ok = True
        for ccy, amt in cash_by_currency.items():
            if amt == ZERO:
                continue
            rate = resolve_point_in_time_fx(ccy, day, fx_map, max_age_days=max_fx_age_days)
            if rate is None:
                day_cash_ok = False
                day_missing_event_fx = True
                missing_fx_events.append((datetime.combine(day, time(23, 59, 59), tzinfo=UTC), ccy))
            else:
                day_cash_total += amt / rate
        day_cash_gbp: Decimal | None = day_cash_total if day_cash_ok else None

        day_market_total = ZERO
        day_market_ok = True
        for sec_id, qty in positions.items():
            if qty == ZERO:
                continue
            sec_ticker = tickers_by_identity.get(sec_id, "")
            native_price = resolve_point_in_time_price(sec_id, sec_ticker, day, prices_map)
            quote_ccy = currencies_map.get(sec_id) or currencies_map.get(sec_ticker) or "GBP"
            rate = resolve_point_in_time_fx(quote_ccy, day, fx_map, max_age_days=max_fx_age_days)
            if native_price is None:
                day_market_ok = False
                missing_price_events.append((day, sec_id))
            elif rate is None:
                day_market_ok = False
                day_missing_event_fx = True
                missing_fx_events.append(
                    (datetime.combine(day, time(23, 59, 59), tzinfo=UTC), quote_ccy)
                )
            else:
                day_market_total += qty * (native_price / rate)
        day_market_gbp: Decimal | None = day_market_total if day_market_ok else None

        day_nav_gbp: Decimal | None = (
            day_cash_gbp + day_market_gbp
            if day_cash_gbp is not None and day_market_gbp is not None
            else None
        )
        day_negative_position = any(qty < ZERO for qty in positions.values())
        day_clean = (
            not day_unmapped_action
            and not day_missing_event_fx
            and not day_negative_event
            and not day_negative_position
            and day_nav_gbp is not None
        )
        daily_snapshots.append(
            {
                "date": day,
                "cash_gbp": day_cash_gbp,
                "market_value_gbp": day_market_gbp,
                "nav_gbp": day_nav_gbp,
                "external_flow_gbp": None if day_external_fx_missing else day_external_flow,
                "weighted_flow_gbp": None if day_external_fx_missing else day_weighted_flow,
                "cash_available": day_cash_ok,
                "market_value_available": day_market_ok,
                "day_clean": day_clean,
                "negative_position": day_negative_position or day_negative_event,
            }
        )

    has_negative = bool(negative_events)
    daily_valuations: list[DailyValuation] = []
    wealth = ONE
    chain_intact = True
    for idx, snap in enumerate(daily_snapshots):
        day = snap["date"]  # type: ignore[assignment]
        c_gbp: Decimal | None = snap["cash_gbp"]  # type: ignore[assignment]
        m_gbp: Decimal | None = snap["market_value_gbp"]  # type: ignore[assignment]
        n_gbp: Decimal | None = snap["nav_gbp"]  # type: ignore[assignment]
        ext_flow: Decimal | None = snap["external_flow_gbp"]  # type: ignore[assignment]
        w_flow: Decimal | None = snap["weighted_flow_gbp"]  # type: ignore[assignment]
        cash_ok: bool = snap["cash_available"]  # type: ignore[assignment]
        market_ok: bool = snap["market_value_available"]  # type: ignore[assignment]
        day_clean: bool = snap["day_clean"]  # type: ignore[assignment]

        daily_ret: Decimal | None = None
        twr_wealth: Decimal | None = None
        if idx == 0:
            interval_eligible = day_clean
            if not interval_eligible:
                chain_intact = False
        else:
            prev_snap = daily_snapshots[idx - 1]
            prev_nav: Decimal | None = prev_snap["nav_gbp"]  # type: ignore[assignment]
            prev_neg: bool = prev_snap["negative_position"]  # type: ignore[assignment]
            interval_eligible = (
                day_clean
                and not prev_neg
                and prev_nav is not None
                and n_gbp is not None
                and ext_flow is not None
                and w_flow is not None
            )
            if not interval_eligible:
                chain_intact = False
            elif prev_nav > ZERO:
                denom = prev_nav + w_flow
                if denom > ZERO:
                    daily_ret = (n_gbp - prev_nav - ext_flow) / denom
                    if chain_intact:
                        wealth = wealth * (ONE + daily_ret)
                        twr_wealth = wealth
                else:
                    interval_eligible = False
                    chain_intact = False

        daily_valuations.append(
            DailyValuation(
                date=day,
                cash_gbp=c_gbp,
                market_value_gbp=m_gbp,
                nav_gbp=n_gbp,
                external_flow_gbp=ext_flow,
                weighted_external_flow_gbp=w_flow,
                daily_return=daily_ret,
                twr_wealth=twr_wealth,
                performance_eligible=interval_eligible,
                cash_available=cash_ok,
                market_value_available=market_ok,
            )
        )

    performance_eligible = chain_intact and bool(daily_valuations)
    final_day = daily_valuations[-1]
    final_twr = (
        final_day.twr_wealth - ONE
        if performance_eligible and final_day.twr_wealth is not None
        else None
    )
    if any(c.realized_net_gbp is None for c in closed_campaigns) or has_negative:
        total_realized_net: Decimal | None = None
    else:
        total_realized_net = sum(
            (c.realized_net_gbp for c in closed_campaigns if c.realized_net_gbp is not None),
            ZERO,
        )

    open_cost_basis = {
        sec_id: camp.remaining_cost_gbp
        for sec_id, camp in campaigns_open.items()
        if not camp.oversold and not camp.fx_missing
    }
    if has_negative or any(c.oversold or c.fx_missing for c in campaigns_open.values()):
        open_realized_price_pnl: Decimal | None = None
    else:
        open_realized_price_pnl = sum(
            (camp.realized_price_pnl_gbp for camp in campaigns_open.values()),
            ZERO,
        )

    non_zero_positions = {k: v for k, v in positions.items() if v != ZERO}
    non_zero_cash = {k: v for k, v in cash_by_currency.items() if v != ZERO}

    return AccountLedgerExpectation(
        cash_by_currency=non_zero_cash,
        cash_gbp=final_day.cash_gbp,
        positions=non_zero_positions,
        market_value_gbp=final_day.market_value_gbp,
        nav_gbp=final_day.nav_gbp,
        external_flow_gbp=None if any_external_fx_missing else total_external_flow_gbp,
        twr=final_twr,
        daily=daily_valuations,
        closed_campaigns=closed_campaigns,
        open_cost_basis_gbp=open_cost_basis,
        open_realized_price_pnl_gbp=open_realized_price_pnl,
        realized_net_gbp=total_realized_net,
        capital_return_gbp=capital_return_gbp,
        performance_eligible=performance_eligible,
        has_unsourced_negative_position=has_negative,
        negative_position_events=negative_events,
        unmapped_actions=unmapped_actions,
        missing_fx_events=missing_fx_events,
        missing_price_events=missing_price_events,
        same_file_unkeyed_duplicates=same_file_dups,
    )


@dataclass(frozen=True)
class CfdLedgerExpectation:
    unique_events: int
    duplicate_events: int
    same_file_ambiguous_duplicates: int
    cash_by_currency: dict[str, Decimal]
    account_cash_flow_gbp: Decimal
    household_external_flow_gbp: Decimal
    internal_transfer_counterflow_gbp: Decimal
    closed_gross_pnl_gbp: Decimal
    fx_fees_gbp: Decimal
    closed_after_fx_pnl_gbp: Decimal
    overnight_interest_gbp: Decimal
    dividend_adjustment_gbp: Decimal
    net_realised_pnl_gbp: Decimal
    realised_cash_equity_proxy_gbp: Decimal
    short_trade_count: int


def _cfd_keyed_identity(row: Mapping[str, str]) -> str | None:
    record_type = row.get("Record Type", "").strip().casefold()
    tx_id = row.get("Transaction ID", "").strip()
    order_id = row.get("Order ID", "").strip()
    pos_id = row.get("Position ID", "").strip()
    if record_type == "transaction" and tx_id:
        return f"tx|{tx_id}"
    if record_type == "order" and order_id:
        return f"order|{order_id}"
    if record_type == "closed position" and pos_id and order_id:
        return f"closed|{pos_id}|{order_id}"
    if record_type == "closed position" and pos_id:
        ts = _parse_utc_timestamp(row.get("Date (UTC)")).isoformat()
        return f"closed|{pos_id}|{ts}"
    return None


def _cfd_unkeyed_signature(row: Mapping[str, str]) -> tuple[object, ...]:
    record_type = row.get("Record Type", "").strip().casefold()
    occurred_at = _parse_utc_timestamp(row.get("Date (UTC)"))
    account_ccy = _normalize_currency(row.get("Account currency"))
    tx_type = row.get("Transaction type", "").strip().casefold()
    amount = _parse_decimal(row.get("Amount (account currency)"))
    div_net = _parse_decimal(row.get("Amount net (account currency)"))
    div_gross = _parse_decimal(row.get("Amount gross (account currency)"))
    gross_res = _parse_decimal(row.get("Result (account currency)"))
    units = _parse_decimal(row.get("Units"))
    return (
        record_type,
        occurred_at,
        account_ccy,
        tx_type,
        row.get("Instrument", "").strip(),
        row.get("Symbol", "").strip(),
        row.get("Direction", "").strip().casefold(),
        _canonical_decimal(units) if units is not None else None,
        _canonical_decimal(amount) if amount is not None else None,
        _canonical_decimal(div_net) if div_net is not None else None,
        _canonical_decimal(div_gross) if div_gross is not None else None,
        _canonical_decimal(gross_res) if gross_res is not None else None,
    )


def replay_cfd_csvs(
    csv_texts: Sequence[str],
    *,
    fx_rates_per_gbp: Mapping[str, Mapping[date, Decimal]] = (),  # type: ignore[assignment]
    max_fx_age_days: int = 7,
) -> CfdLedgerExpectation:
    """Independently compute CFD event deduplication, cash flows, and P&L in Decimal."""
    by_key: dict[str, tuple[dict[str, str], tuple[tuple[str, str], ...]]] = {}
    unkeyed_by_sig: dict[tuple[object, ...], list[dict[str, str]]] = {}
    same_file_ambiguous = 0
    total_rows = 0
    seen_file_hashes: set[str] = set()
    file_unkeyed_counts: dict[tuple[object, ...], list[int]] = {}

    for text in csv_texts:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        is_exact_file_reupload = digest in seen_file_hashes
        seen_file_hashes.add(digest)

        reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
        if reader.fieldnames is None:
            raise ValueError("CFD export has no CSV header")

        per_file_unkeyed: dict[tuple[object, ...], list[dict[str, str]]] = {}
        for raw_row in reader:
            row = {str(k).strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}
            if not any(row.values()):
                continue
            total_rows += 1
            keyed_id = _cfd_keyed_identity(row)
            economic = _normalize_export_row_for_key(row, numeric_cols=NUMERIC_CFD_COLUMNS)
            if keyed_id is not None:
                prev = by_key.get(keyed_id)
                if prev is not None and prev[1] != economic:
                    raise ValueError(f"conflicting CFD rows for {keyed_id}")
                by_key[keyed_id] = (row, economic)
            else:
                sig = _cfd_unkeyed_signature(row)
                per_file_unkeyed.setdefault(sig, []).append(row)

        if not is_exact_file_reupload:
            for sig, rows in per_file_unkeyed.items():
                if len(rows) > 1:
                    same_file_ambiguous += len(rows) - 1
                file_unkeyed_counts.setdefault(sig, []).append(len(rows))
                existing = unkeyed_by_sig.get(sig, [])
                if len(rows) > len(existing):
                    unkeyed_by_sig[sig] = rows

    events: list[dict[str, str]] = [entry[0] for entry in by_key.values()]
    for rows in unkeyed_by_sig.values():
        events.extend(rows)
    events.sort(key=lambda r: _parse_utc_timestamp(r["Date (UTC)"]))

    cash_by_ccy: dict[str, Decimal] = {}
    acct_flow_gbp = ZERO
    household_ext_gbp = ZERO
    internal_transfer_gbp = ZERO
    closed_gross_gbp = ZERO
    fx_fees_gbp = ZERO
    closed_after_fx_gbp = ZERO
    overnight_gbp = ZERO
    dividend_adj_gbp = ZERO
    short_trades = 0
    fx_map = dict(fx_rates_per_gbp)

    for row in events:
        occurred_at = _parse_utc_timestamp(row["Date (UTC)"])
        ccy = _normalize_currency(row["Account currency"])
        rate = resolve_point_in_time_fx(
            ccy, occurred_at.date(), fx_map, max_age_days=max_fx_age_days
        )
        if rate is None:
            raise ValueError(f"missing FX rate for {ccy} on {occurred_at.date()}")
        rec_type = row["Record Type"].strip().casefold()
        if rec_type == "transaction":
            tx_type = row.get("Transaction type", "").strip().casefold()
            amt = _parse_decimal(row.get("Amount (account currency)")) or ZERO
            gbp = amt / rate
            cash_by_ccy[ccy] = cash_by_ccy.get(ccy, ZERO) + amt
            acct_flow_gbp += gbp
            if tx_type in {"deposit", "withdrawal"}:
                household_ext_gbp += gbp
            elif tx_type == "transfer":
                info = row.get("Info", "").strip().casefold()
                if "invest" in info or "isa" in info:
                    internal_transfer_gbp += gbp
        elif rec_type == "overnight interest":
            amt = _parse_decimal(row.get("Amount (account currency)")) or ZERO
            cash_by_ccy[ccy] = cash_by_ccy.get(ccy, ZERO) + amt
            overnight_gbp += amt / rate
        elif rec_type == "dividend adjustment":
            amt = _parse_decimal(row.get("Amount net (account currency)"))
            if amt is None:
                amt = _parse_decimal(row.get("Amount gross (account currency)")) or ZERO
            cash_by_ccy[ccy] = cash_by_ccy.get(ccy, ZERO) + amt
            dividend_adj_gbp += amt / rate
        elif rec_type == "closed position":
            if row.get("Direction", "").strip().casefold() == "sell":
                short_trades += 1
            gross = _parse_decimal(row.get("Result (account currency)")) or ZERO
            fx_fee = _parse_decimal(row.get("FX fee (account currency)"))
            after_fx = _parse_decimal(row.get("Result after FX fee (account currency)"))
            if after_fx is None:
                after_fx = gross + (fx_fee or ZERO)
            if fx_fee is None:
                fx_fee = after_fx - gross
            emb_ov = _parse_decimal(row.get("Overnight interest (account currency)")) or ZERO
            emb_div = _parse_decimal(row.get("Dividend adjustment (account currency)")) or ZERO
            cash_by_ccy[ccy] = cash_by_ccy.get(ccy, ZERO) + after_fx + emb_ov + emb_div
            closed_gross_gbp += gross / rate
            fx_fees_gbp += fx_fee / rate
            closed_after_fx_gbp += after_fx / rate
            overnight_gbp += emb_ov / rate
            dividend_adj_gbp += emb_div / rate

    net_realised = closed_after_fx_gbp + overnight_gbp + dividend_adj_gbp
    return CfdLedgerExpectation(
        unique_events=len(events),
        duplicate_events=total_rows - len(events),
        same_file_ambiguous_duplicates=same_file_ambiguous,
        cash_by_currency={k: v for k, v in cash_by_ccy.items() if v != ZERO},
        account_cash_flow_gbp=acct_flow_gbp,
        household_external_flow_gbp=household_ext_gbp,
        internal_transfer_counterflow_gbp=internal_transfer_gbp,
        closed_gross_pnl_gbp=closed_gross_gbp,
        fx_fees_gbp=fx_fees_gbp,
        closed_after_fx_pnl_gbp=closed_after_fx_gbp,
        overnight_interest_gbp=overnight_gbp,
        dividend_adjustment_gbp=dividend_adj_gbp,
        net_realised_pnl_gbp=net_realised,
        realised_cash_equity_proxy_gbp=acct_flow_gbp + net_realised,
        short_trade_count=short_trades,
    )


@dataclass(frozen=True)
class BrokerSnapshotBaseline:
    fetched_at: datetime
    cash_gbp: Decimal
    investments_gbp: Decimal
    total_gbp: Decimal


def verify_broker_snapshot_baseline(
    payload: Mapping[str, Any],
    *,
    tolerance: Decimal = Decimal("0.02"),
) -> BrokerSnapshotBaseline:
    """Independently verify a raw broker snapshot payload for baseline eligibility."""
    fetched_raw = payload.get("fetched_at_utc") or payload.get("fetched_at")
    if not fetched_raw:
        raise ValueError("broker snapshot missing fetched_at timestamp")
    fetched_at = _parse_utc_timestamp(fetched_raw)

    summary = payload.get("account_summary")
    if not isinstance(summary, Mapping):
        raise ValueError("broker snapshot missing account_summary")
    if _normalize_currency(summary.get("currency")) != "GBP":
        raise ValueError("broker snapshot account_summary must be GBP")
    total_val = _parse_decimal(summary.get("totalValue"))
    if total_val is None:
        raise ValueError("broker snapshot missing totalValue")

    cash_block = summary.get("cash")
    if not isinstance(cash_block, Mapping):
        raise ValueError("broker snapshot missing cash breakdown")
    avail = _parse_decimal(cash_block.get("availableToTrade")) or ZERO
    reserved = _parse_decimal(cash_block.get("reservedForOrders")) or ZERO
    in_pies = _parse_decimal(cash_block.get("inPies")) or ZERO
    if avail < ZERO or reserved < ZERO or in_pies < ZERO:
        raise ValueError("broker snapshot cash components cannot be negative")
    core_cash = avail + reserved

    inv_block = summary.get("investments")
    if not isinstance(inv_block, Mapping):
        raise ValueError("broker snapshot missing investments breakdown")
    inv_gbp = _parse_decimal(inv_block.get("currentValue"))
    if inv_gbp is None:
        raise ValueError("broker snapshot missing investments.currentValue")

    positions = payload.get("positions")
    if not isinstance(positions, Sequence) or isinstance(positions, (str, bytes)):
        raise ValueError("broker snapshot missing positions list")
    pos_sum = ZERO
    for pos in positions:
        if not isinstance(pos, Mapping):
            raise ValueError("invalid position entry")
        impact = pos.get("walletImpact")
        if not isinstance(impact, Mapping) or _normalize_currency(impact.get("currency")) != "GBP":
            raise ValueError("position missing GBP walletImpact")
        val = _parse_decimal(impact.get("currentValue"))
        if val is None:
            raise ValueError("position missing currentValue")
        pos_sum += val

    # Trading 212 reports two valid pie-cash layouts:
    # (1) totalValue counts inPies separately on top of core cash + filled investments;
    # (2) totalValue leaves out separate inPies because it is embedded inside
    #     investments.currentValue (reclassified to cash), or totalValue simply omits it.
    candidates: list[tuple[Decimal, Decimal]] = [
        (core_cash + in_pies, inv_gbp),
        (core_cash, inv_gbp),
    ]
    if in_pies > ZERO and inv_gbp >= in_pies:
        candidates.append((core_cash + in_pies, inv_gbp - in_pies))

    valid_layouts = [
        (
            abs(cand_inv - pos_sum) + abs((cand_cash + cand_inv) - total_val),
            cand_cash,
            cand_inv,
        )
        for cand_cash, cand_inv in dict.fromkeys(candidates)
        if abs(cand_inv - pos_sum) <= tolerance
        and abs((cand_cash + cand_inv) - total_val) <= tolerance
    ]
    if not valid_layouts:
        if all(abs(cand_inv - pos_sum) > tolerance for cand_cash, cand_inv in candidates):
            raise ValueError(f"positions sum {pos_sum} does not reconcile to investments {inv_gbp}")
        raise ValueError(
            f"cash {core_cash} (inPies={in_pies}) + investments {inv_gbp} != totalValue {total_val}"
        )

    valid_layouts.sort(key=lambda item: item[0])
    _, cash_gbp, resolved_inv_gbp = valid_layouts[0]
    return BrokerSnapshotBaseline(
        fetched_at=fetched_at,
        cash_gbp=cash_gbp,
        investments_gbp=resolved_inv_gbp,
        total_gbp=total_val,
    )


@dataclass(frozen=True)
class HouseholdDailyRow:
    date: date
    invest: Decimal | None
    isa: Decimal | None
    total: Decimal | None
    total_net_contributions: Decimal | None
    aligned: bool
    flow_status: str
    valuation_available: bool = True
    flows_complete: bool = True


def aggregate_household_daily(
    *,
    invest_rows: Sequence[DailyValuation] = (),
    isa_rows: Sequence[DailyValuation] = (),
    expected_accounts: Sequence[str] = (),
) -> list[HouseholdDailyRow]:
    """Combine Invest and ISA while tracking date alignment, valuation, and flow completeness."""
    by_date_a = {r.date: r for r in invest_rows}
    by_date_b = {r.date: r for r in isa_rows}
    raw_dates = sorted(set(by_date_a) | set(by_date_b))
    if not raw_dates:
        return []
    all_dates = _business_dates(raw_dates[0], raw_dates[-1], extra_dates=raw_dates)
    min_a = min(by_date_a) if by_date_a else None
    max_a = max(by_date_a) if by_date_a else None
    min_b = min(by_date_b) if by_date_b else None
    max_b = max(by_date_b) if by_date_b else None
    expected_set = set(expected_accounts)
    explicit_both = {"invest", "isa"} <= expected_set
    require_both = bool(by_date_a and by_date_b) or explicit_both

    last_a: Decimal | None = None
    last_b: Decimal | None = None
    cum_a = ZERO
    cum_b = ZERO
    cum_a_complete = True
    cum_b_complete = True
    last_aligned_total: Decimal | None = None
    last_aligned_contrib: Decimal | None = None
    out: list[HouseholdDailyRow] = []

    for d in all_dates:
        ra = by_date_a.get(d)
        rb = by_date_b.get(d)
        a_started = min_a is not None and d >= min_a
        b_started = min_b is not None and d >= min_b
        a_active = explicit_both or a_started
        b_active = explicit_both or b_started

        if ra is not None:
            last_a = ra.nav_gbp
            if ra.external_flow_gbp is None:
                cum_a_complete = False
            else:
                cum_a += ra.external_flow_gbp
        elif a_started and max_a is not None and d < max_a:
            cum_a_complete = False

        if rb is not None:
            last_b = rb.nav_gbp
            if rb.external_flow_gbp is None:
                cum_b_complete = False
            else:
                cum_b += rb.external_flow_gbp
        elif b_started and max_b is not None and d < max_b:
            cum_b_complete = False

        a_missing = ra is None and require_both and a_active
        b_missing = rb is None and require_both and b_active
        aligned = not a_missing and not b_missing

        valuation_available = (
            aligned
            and (ra is not None or rb is not None)
            and (ra is None or ra.nav_gbp is not None)
            and (rb is None or rb.nav_gbp is not None)
        )
        flows_complete = (
            aligned and (not a_active or cum_a_complete) and (not b_active or cum_b_complete)
        )

        if valuation_available:
            parts = [
                v
                for v in (
                    ra.nav_gbp if ra is not None else None,
                    rb.nav_gbp if rb is not None else None,
                )
                if v is not None
            ]
            total: Decimal | None = sum(parts, ZERO) if parts else None
            last_aligned_total = total
        elif not aligned:
            total = last_aligned_total
        else:
            total = None

        if flows_complete:
            total_contrib: Decimal | None = cum_a + cum_b
        elif (a_active and not cum_a_complete) or (b_active and not cum_b_complete):
            total_contrib = None
        elif not aligned:
            total_contrib = last_aligned_contrib
        else:
            total_contrib = None

        if aligned and valuation_available and flows_complete:
            last_aligned_contrib = total_contrib
            status = "daily_official"
        else:
            status = "unverified"

        out.append(
            HouseholdDailyRow(
                date=d,
                invest=ra.nav_gbp if ra is not None else last_a,
                isa=rb.nav_gbp if rb is not None else last_b,
                total=total,
                total_net_contributions=total_contrib,
                aligned=aligned,
                flow_status=status,
                valuation_available=valuation_available,
                flows_complete=flows_complete,
            )
        )
    return out
