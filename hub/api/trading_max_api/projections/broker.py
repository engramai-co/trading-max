"""Reconcile fresh broker totals with the last canonical positions."""

from __future__ import annotations

from datetime import UTC, datetime
from math import fsum, isfinite

from trading_max.analytics.accounts import retained_balances

from .values import JsonObject, nullable_number, number_value


def broker_balances(broker: JsonObject) -> JsonObject:
    return broker.get("aligned_totals") or {
        key: sum(
            number_value(row.get(key))
            for code, row in broker["accounts"].items()
            if code in ("A", "B")
        )
        for key in ("total_value_gbp", "cash_gbp", "investments_value_gbp")
    }


def broker_observed_at(account: JsonObject) -> datetime | None:
    raw = account.get("fetched_at") or account.get("fetched_at_utc")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def positions_observed_at(account: JsonObject) -> str | None:
    """When an account's positions (and their prices) were observed."""

    value = account.get(
        "positions_observed_at", account.get("fetched_at") or account.get("fetched_at_utc")
    )
    return str(value) if value else None


def _verified_live_positions(account: JsonObject) -> list[JsonObject] | None:
    """Return live positions only when the payload still reconciles locally."""

    checks = account.get("checks")
    positions = account.get("positions")
    if (
        account.get("positions_status") != "verified"
        or not isinstance(checks, dict)
        or checks.get("positions_match_investments") is not True
        or not isinstance(positions, list)
    ):
        return None

    investments = nullable_number(account.get("investments_value_gbp"))
    if investments is None or not isfinite(investments):
        return None
    normalized: list[JsonObject] = []
    position_value = 0.0
    for raw_position in positions:
        if not isinstance(raw_position, dict):
            return None
        current_value = nullable_number(raw_position.get("current_value_gbp"))
        if current_value is None or not isfinite(current_value):
            return None
        position_value += current_value
        normalized.append(raw_position)

    tolerance = nullable_number(account.get("position_tolerance_gbp"))
    if tolerance is None or not isfinite(tolerance) or tolerance < 0:
        tolerance = max(0.02, abs(investments) * 0.0005)
    if abs(position_value - investments) > tolerance + 1e-9:
        return None
    return normalized


def _live_unrealized_pnl(account: JsonObject, positions: list[JsonObject] | None) -> float | None:
    key = "unrealized_profit_loss_gbp"
    rows = [account] if account.get(key) is not None else positions
    if rows is None:
        return None
    amounts = []
    for row in rows:
        value = row.get(key)
        amount = nullable_number(value)
        if isinstance(value, bool) or amount is None or not isfinite(amount):
            return None
        amounts.append(amount)
    return fsum(amounts)


def overlay_live_broker_snapshot(
    canonical: JsonObject,
    live: JsonObject | None,
) -> JsonObject:
    """Overlay fresh broker totals and reconciliation-safe live positions."""

    if not isinstance(live, dict):
        return canonical
    canonical_accounts = canonical.get("accounts")
    live_accounts = live.get("accounts")
    if not isinstance(canonical_accounts, dict) or not isinstance(live_accounts, dict):
        return canonical

    merged_accounts = dict(canonical_accounts)
    overlaid = False
    for code in ("A", "B"):
        raw_canonical = canonical_accounts.get(code)
        raw_live = live_accounts.get(code)
        if not isinstance(raw_canonical, dict) or not isinstance(raw_live, dict):
            continue
        canonical_time = broker_observed_at(raw_canonical)
        live_time = broker_observed_at(raw_live)
        if live_time is None or (canonical_time is not None and live_time < canonical_time):
            continue

        account = dict(raw_canonical)
        account["fetched_at"] = raw_live.get("fetched_at") or raw_live.get("fetched_at_utc")
        account["positions_observed_at"] = positions_observed_at(raw_canonical)
        account.pop("pie_cash_in_investments_gbp", None)
        for key in (
            "profile",
            "source",
            "total_value_gbp",
            "cash_gbp",
            "investments_value_gbp",
            "position_value_gbp",
            "pie_cash_in_investments_gbp",
            "position_delta_gbp",
            "position_tolerance_gbp",
            "positions_status",
            "checks",
        ):
            if key in raw_live:
                account[key] = raw_live[key]
        live_positions = _verified_live_positions(raw_live)
        unrealized = _live_unrealized_pnl(raw_live, live_positions)
        if unrealized is not None:
            account["unrealized_profit_loss_gbp"] = unrealized
            account["unrealized_pnl_as_of"] = account["fetched_at"]
        if live_positions is not None:
            account["positions"] = live_positions
            account["positions_observed_at"] = positions_observed_at(raw_live)
        merged_accounts[code] = account
        overlaid = True

    if not overlaid:
        return canonical
    merged = {**canonical, "accounts": merged_accounts}
    mixed = any(
        merged_accounts[code] is row
        for code, row in canonical_accounts.items()
        if code in ("A", "B")
    )
    if live.get("aligned_totals") and len(canonical_accounts) == 1:
        merged["aligned_totals"] = broker_balances({"accounts": merged_accounts})
    elif mixed or live.get("aligned_totals"):
        merged.update(retained_balances(canonical, live))
    else:
        merged.pop("aligned_totals", None)
        merged.pop("aligned_totals_as_of", None)
    if live.get("generated_at_utc"):
        merged["generated_at_utc"] = live["generated_at_utc"]
    return merged
