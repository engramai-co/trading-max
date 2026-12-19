from __future__ import annotations

import csv
import io
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from trading_max.analytics.accounts import account_snapshot_metrics
from trading_max.analytics.historical_nav import HistoricalNavError, reconstruct_historical_nav
from trading_max.analytics.ledger import load_transactions
from trading_max.ingestion.brokers.trading212 import (
    Trading212ExportSchemaError,
    Trading212ReconciliationError,
    merge_export_csv_files,
    snapshot_from_payload,
)

from .counterexample_harness import (
    CASH_ONLY_COLUMNS,
    FULL_INVEST_COLUMNS,
    KnownDefectFailure,
    format_csv,
    history_loader_from_maps,
    invest_row,
    snapshot_payload,
)
from .independent_money_ledger import verify_broker_snapshot_baseline


def _summary(total: str, invested: str, pies: str) -> dict[str, Any]:
    payload = snapshot_payload(
        fetched_at_utc="2026-01-08T20:00:00Z",
        cash_gbp="10.11",
        investments_gbp=invested,
        positions=[
            {
                "ticker": "AAA",
                "isin": "GB0000000001",
                "quantity": "1",
                "current_value_gbp": "100.00",
            }
        ],
    )
    summary = payload["account_summary"]
    summary["totalValue"] = total
    summary["cash"].update(reservedForOrders="2.34", inPies=pies)
    return payload


@pytest.mark.parametrize(
    ("total", "invested", "pies", "counted_cash", "reported_cash"),
    [
        pytest.param("112.45", "100.00", "0.00", "12.45", "12.45", id="reserved"),
        pytest.param("116.12", "100.00", "3.67", "16.12", "16.12", id="pie-separate"),
        pytest.param("116.12", "103.67", "3.67", "12.45", "16.12", id="pie-embedded"),
        pytest.param(
            "112.45",
            "100.00",
            "3.67",
            "12.45",
            "12.45",
            id="pie-omitted",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefectFailure,
                reason=(
                    "Strict reconciliation deducts disclosed pie cash from filled investments "
                    "even when total and investments both exclude it"
                ),
            ),
        ),
    ],
)
def test_reserved_and_pie_cash_reconcile_to_filled_positions(
    total: str, invested: str, pies: str, counted_cash: str, reported_cash: str
) -> None:
    payload = _summary(total, invested, pies)
    expected = verify_broker_snapshot_baseline(payload)
    assert expected.cash_gbp == Decimal(reported_cash)
    assert expected.investments_gbp == Decimal("100.00")
    try:
        snapshot = snapshot_from_payload("invest", "live", payload)
    except Trading212ReconciliationError as exc:
        assert exc.failed_checks == ("positions_match_investments",)
        assert "position_delta_gbp=3.67;" in str(exc)
        raise KnownDefectFailure(str(exc)) from exc
    assert snapshot.account.cash_total == Decimal(counted_cash)
    metrics = account_snapshot_metrics("invest", snapshot)
    assert metrics.cash_gbp == expected.cash_gbp
    assert metrics.investments_value_gbp == expected.investments_gbp
    assert metrics.total_value_gbp == expected.cash_gbp + expected.investments_gbp


@pytest.mark.parametrize(
    ("total", "pies", "delta"),
    [
        pytest.param("110.11", "0.00", "2.34", id="reserved-omitted"),
        pytest.param("119.79", "3.67", "-3.67", id="pie-counted-twice"),
    ],
)
def test_invalid_cash_total_is_rejected(total: str, pies: str, delta: str) -> None:
    payload = _summary(total, "100.00", pies)
    with pytest.raises(Trading212ReconciliationError) as caught:
        snapshot_from_payload("invest", "live", payload)
    assert caught.value.failed_checks == ("cash_plus_investments_matches_total",)
    assert f"account_total_delta_gbp={delta};" in str(caught.value)


def _daily_nav(
    tmp_path: Path,
    currency: str,
    trade_price: str,
    closes: tuple[str, str],
    *,
    prior_fx: bool = True,
) -> dict[str, dict[str, str]]:
    rows = [
        invest_row("Deposit", "2026-01-05 08:00:00", "90.00", rid="cash"),
        invest_row("Deposit", "2026-01-05 09:00:00", "12.00", total_currency="USD", rid="usd1"),
        invest_row("Deposit", "2026-01-06 09:00:00", "12.00", total_currency="USD", rid="usd2"),
        invest_row(
            "Market buy",
            "2026-01-05 10:00:00",
            "37.02",
            rid="buy",
            isin="GB0000000001",
            ticker="AAA",
            shares="3",
            price=trade_price,
            price_currency=currency,
            exchange_rate="100" if currency == "GBX" else "1",
        ),
    ]
    path = tmp_path / "ledger.csv"
    path.write_text(format_csv(FULL_INVEST_COLUMNS, rows), encoding="utf-8")
    rates = {date(2026, 1, 5): Decimal("1.50"), date(2026, 1, 7): Decimal("1.60")}
    if prior_fx:
        rates[date(2026, 1, 2)] = Decimal("1.20")
    prices = {date(2026, 1, 5): Decimal(closes[0]), date(2026, 1, 6): Decimal(closes[1])}
    result = reconstruct_historical_nav(
        export_path=path,
        account={
            "fetched_at": "2026-01-08T20:00:00Z",
            "cash_gbp": "67.98",
            "investments_value_gbp": "37.05",
            "total_value_gbp": "105.03",
            "positions": [
                {
                    "ticker": "AAA",
                    "isin": "GB0000000001",
                    "quantity": "3",
                    "price_currency": currency,
                }
            ],
        },
        history_loader=history_loader_from_maps({"GBPUSD=X": rates, "AAA.L": prices}),
    )
    return {row["Date"]: row for row in csv.DictReader(io.StringIO(result.content.decode()))}


@pytest.mark.parametrize(
    ("currency", "price", "next_price"), [("GBX", "1234", "1235"), ("GBP", "12.34", "12.35")]
)
def test_sterling_quotes_and_dated_usd_wallet(
    tmp_path: Path, currency: str, price: str, next_price: str
) -> None:
    nav = _daily_nav(tmp_path, currency, price, (price, next_price))
    for day, flow, cash, value, total in [
        ("2026-01-05", "100.00", "60.98", "37.02", "98.00"),
        ("2026-01-06", "8.00", "68.98", "37.05", "106.03"),
        ("2026-01-07", "0.00", "67.98", "37.05", "105.03"),
    ]:
        row = nav[day]
        assert row["PerformanceStatus"] == "eligible"
        assert Decimal(row["ExternalFlowGBP"]) == Decimal(flow)
        assert Decimal(row["CashGBP"]) == Decimal(cash)
        assert Decimal(row["MarketValueGBP"]) == Decimal(value)
        assert Decimal(row["SyntheticNAVGBP"]) == Decimal(total)


def test_gbx_listing_rejects_prices_matching_neither_pounds_nor_pence(tmp_path: Path) -> None:
    with pytest.raises(HistoricalNavError, match="AAA: market history does not reconcile"):
        _daily_nav(tmp_path, "GBX", "1234", ("123.40", "123.50"))


def test_missing_prior_fx_blocks_flow_but_not_the_completed_days_valuation(tmp_path: Path) -> None:
    nav = _daily_nav(tmp_path, "GBP", "12.34", ("12.34", "12.35"), prior_fx=False)
    first = nav["2026-01-05"]
    assert first["ExternalFlowGBP"] == ""
    assert "2026-01-05 USD FX missing event" in first["FxEvidence"]
    assert Decimal(first["SyntheticNAVGBP"]) == Decimal("98.00")
    assert Decimal(nav["2026-01-06"]["ExternalFlowGBP"]) == Decimal("8.00")
    for row in nav.values():
        assert row["PerformanceStatus"] == "unavailable_fx"
        assert row["DailyReturn"] == ""


def _exports(tmp_path: Path, amount: str, rid: str = "") -> list[Path]:
    paths = [tmp_path / "first.csv", tmp_path / "second.csv"]
    for path, total in zip(paths, ("10.10", amount), strict=True):
        row = invest_row("Deposit", "2026-01-05 09:00:00", total, rid=rid)
        path.write_text(format_csv(CASH_ONLY_COLUMNS, [row]), encoding="utf-8")
    return paths


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        pytest.param("10.100", ["10.10"], id="reformatted"),
        pytest.param("10.11", ["10.10", "10.11"], id="one-penny-apart"),
    ],
)
def test_idless_export_overlap_compares_exact_amounts(
    tmp_path: Path, amount: str, expected: list[str]
) -> None:
    exports = _exports(tmp_path, amount)
    merged = merge_export_csv_files(exports, tmp_path / "merged.csv")
    amounts = [Decimal(value) for value in expected]
    with merged.open(encoding="utf-8", newline="") as handle:
        assert sorted(Decimal(row["Total"]) for row in csv.DictReader(handle)) == amounts
    for paths in (exports, [merged]):
        assert sorted(Decimal(value) for value in load_transactions(paths)["Total"]) == amounts


def test_repeated_export_id_with_changed_amount_fails(tmp_path: Path) -> None:
    with pytest.raises(Trading212ExportSchemaError, match="conflicting"):
        merge_export_csv_files(_exports(tmp_path, "10.11", "dep"), tmp_path / "merged.csv")
