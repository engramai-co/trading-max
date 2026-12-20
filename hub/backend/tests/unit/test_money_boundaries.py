import csv
import json
from datetime import UTC, datetime
from decimal import Decimal

import pandas as pd
import pytest
from trading_max.analytics.diluted_cost import calculate_diluted_cost
from trading_max.analytics.fx import FxQuote, HistoricalFxResolver
from trading_max.analytics.historical_nav import (
    HistoricalNavError,
    parse_broker_snapshot_evidence,
    reconstruct_historical_nav,
    validate_cash_only_csv_currencies,
)
from trading_max.analytics.ledger import (
    Campaign,
    diluted_cost_rows,
    load_transactions,
    reconstruct_campaigns,
    transaction_marker_rows,
)
from trading_max.analytics.nav import append_valuation
from trading_max.domain.broker_balance import (
    broker_balance_tolerance,
    format_broker_decimal,
    parse_broker_decimal,
    reconcile_broker_balance,
    reconcile_broker_components,
)

from hub.backend.tests.unit.test_gbp_ledger import export, ledger_row

STAMP = datetime(2026, 1, 6, 12, tzinfo=UTC)
HEADER = "Action,Time (UTC),ID,Total,Currency (Total)\n"
DEPOSIT = "Deposit,2026-01-05 10:00:00,dep,10.01,GBP\n"
ACCOUNT = {
    "positions": [],
    "fetched_at": STAMP.isoformat(),
    "total_value_gbp": "10.01",
    "cash_gbp": "10.01",
    "investments_value_gbp": "0.00",
}


def test_recovered_capital_can_exceed_cost_but_unverified_cash_is_rejected():
    campaign = Campaign(
        "AAA",
        "Alpha",
        pd.Timestamp(STAMP),
        buy_settlement_cash=80,
        sell_settlement_cash=89.5,
        distributions=0.5,
    )
    metrics = calculate_diluted_cost(campaign, "2")
    assert metrics.net_buy_cash_out_gbp == Decimal("80.00")
    assert metrics.recovered_cash_gbp == Decimal("90.00")
    assert metrics.capital_recovery_ratio == Decimal("1.125")
    assert metrics.diluted_cost_gbp == Decimal("-10.00")
    assert metrics.diluted_cost_per_share_gbp == Decimal("-5.00")
    campaign.issues.append("missing FX")
    with pytest.raises(ValueError, match=r"^diluted cost requires verified GBP campaign amounts$"):
        calculate_diluted_cost(campaign, 2)


def test_distinct_isins_sharing_ticker_require_exact_position_match(tmp_path):
    first = {**ledger_row(currency="GBP", total=10.01), "ISIN": "GB1"}
    second = {**ledger_row(day=6, currency="GBP", total=22.37), "ISIN": "GB2"}
    transactions = export(tmp_path, [first, second])
    holding = {"ticker": "AAA", "quantity": 2}
    with pytest.raises(ValueError, match="ambiguous open campaigns"):
        reconstruct_campaigns(transactions)
    with pytest.raises(ValueError, match="ambiguous open campaigns"):
        diluted_cost_rows("A", transactions, [holding])
    with pytest.raises(ValueError, match="no open campaign"):
        diluted_cost_rows("A", transactions, [{"ticker": "BBB", "quantity": 2}])
    with pytest.raises(ValueError, match="ledger quantity"):
        diluted_cost_rows("A", transactions, [{**holding, "isin": "GB2", "quantity": 1}])
    rows = diluted_cost_rows(
        "A", transactions, [{**holding, "isin": "GB2"}, {**holding, "isin": "GB1"}]
    )
    assert [Decimal(str(row["diluted_cost_gbp"])) for row in rows] == [
        Decimal("22.37"),
        Decimal("10.01"),
    ]


def test_markers_keep_only_dated_identifiable_trades():
    trade = {
        "Ticker": "abcl_EQ",
        "Time": pd.Timestamp(STAMP),
        "Action": "Market buy",
        "TotalN": 10.01,
        "Currency (Total)": "GBP",
        "Shares": 2,
    }
    rows = pd.DataFrame([trade, {**trade, "Ticker": ""}, {**trade, "Time": pd.NaT}])
    markers = transaction_marker_rows({"ISA": rows}, [{}, {"ticker": "ABC"}])
    assert len(markers) == 1
    marker = markers[0]
    assert (marker["ticker"], marker["date"], marker["buy_quantity"]) == ("ABC", "2026-01-06", 2)
    assert [Decimal(str(fill["amount"])) for fill in marker["fills"]] == [Decimal("10.01")]


def test_incomplete_exports_do_not_produce_a_ledger(tmp_path):
    with pytest.raises(FileNotFoundError, match="no Trading 212"):
        load_transactions([])
    path = tmp_path / "export.csv"
    with pytest.raises(FileNotFoundError, match="missing Trading 212"):
        load_transactions([path])
    path.write_text(HEADER + DEPOSIT.replace("2026-01-05", "2026-02-31"))
    with pytest.raises(ValueError, match="invalid Time"):
        load_transactions([path])


@pytest.mark.parametrize("amount", [True, " ", "Infinity", Decimal("NaN")])
def test_invalid_cash_is_never_a_nav_component(amount):
    with pytest.raises(ValueError, match="cash"):
        append_valuation("", date="2026-01-06", value="10.01", cash=amount, invested=0)


def test_nonfinite_balance_cannot_be_persisted():
    with pytest.raises(ValueError, match="non-finite"):
        format_broker_decimal(Decimal("Infinity"))


@pytest.mark.parametrize(
    ("day", "observed", "reason"),
    [
        ("2026-01-05", None, "precedes retained history"),
        ("2026-01-06", "2026-01-06T12:00:00", "time zone"),
        ("2026-01-06", "2026-01-06T00:00:00+01:00", "valuation date"),
        ("2026-01-06", "2026-01-06T11:59:59Z", "precedes retained observation"),
    ],
)
def test_nav_cannot_rewrite_a_later_mark(day, observed, reason):
    text = "Date,SyntheticNAVGBP,ObservedAt\n2026-01-05,10.01,2026-01-05T12:00:00Z\n2026-01-06,10.02,2026-01-06T12:00:00Z\n"
    with pytest.raises(ValueError, match=reason):
        append_valuation(text, date=day, value="10.00", observed_at=observed)


def test_bad_fx_cache_or_provider_rate_cannot_replace_last_good_close(tmp_path):
    def history(symbol, start, end):
        assert symbol == "GBPUSD=X"
        return pd.DataFrame(
            {"Close": [1.25, 0]}, index=pd.to_datetime(["2026-01-04", "2026-01-05"])
        )

    resolver = HistoricalFxResolver(tmp_path, history_loader=history, clock=lambda: STAMP)
    assert resolver("US", STAMP) is None
    assert resolver("USD", STAMP.replace(year=2027)) is None
    with pytest.raises(ValueError, match="positive"):
        FxQuote("USD", Decimal(0), STAMP, "synthetic").to_gbp(Decimal("12.55"))
    assert resolver("USD", STAMP).to_gbp(Decimal("12.55")) == Decimal("10.04")
    path = next(tmp_path.glob("*.json"))
    cached = json.loads(path.read_text())
    cached["quotes"].append(
        {**cached["quotes"][0], "native_per_gbp": "-1", "observed_at": STAMP.isoformat()}
    )
    path.write_text(json.dumps(cached))
    reloaded = HistoricalFxResolver(tmp_path, history_loader=history, clock=lambda: STAMP)
    assert reloaded("USD", STAMP).to_gbp(Decimal("12.55")) == Decimal("10.04")


@pytest.mark.parametrize(
    "partial",
    [
        {"fetched_at": None},
        {"fetched_at": "2026-01-06"},
        {"account_summary": {"cash": {}}},
        {"investments_value_gbp": None},
    ],
)
def test_partial_observations_cannot_override_a_verified_balance(partial):
    assert parse_broker_snapshot_evidence({**ACCOUNT, **partial}) is None
    assert parse_broker_snapshot_evidence(ACCOUNT).total == Decimal("10.01")


def test_cash_only_detection_requires_complete_readable_rows(tmp_path):
    path = tmp_path / "cash.csv"
    assert not validate_cash_only_csv_currencies(path)
    with pytest.raises(HistoricalNavError, match="unreadable"):
        validate_cash_only_csv_currencies(path, force=True)
    for text in ["Action,Total\nDeposit,10.01\n", HEADER, HEADER + DEPOSIT + "Deposit,partial\n"]:
        path.write_text(text)
        assert not validate_cash_only_csv_currencies(path)
    path.write_text(HEADER + DEPOSIT + "Deposit,partial\n" + DEPOSIT.replace("GBP", "USD"))
    with pytest.raises(HistoricalNavError, match="USD"):
        validate_cash_only_csv_currencies(path, force=True)
    path.write_text(HEADER + DEPOSIT)
    result = reconstruct_historical_nav(export_path=path, account=ACCOUNT)
    rows = list(csv.DictReader(result.content.decode().splitlines()))
    assert [Decimal(row["SyntheticNAVGBP"]) for row in rows] == [Decimal("10.01")] * 2
    assert [Decimal(row["ExternalFlowGBP"]) for row in rows] == [Decimal("10.01"), Decimal("0.00")]


@pytest.mark.parametrize(
    ("stamp", "previous", "sidecar", "reason"),
    [
        ("2026-01-06T12:00:00", None, None, "time zone"),
        (STAMP.isoformat(), "2026-01-05T12:00:00", None, "previous broker observation"),
        (STAMP.isoformat(), "2026-01-04T23:59:59Z", None, "previous broker observation"),
        (STAMP.isoformat(), None, {}, "no items"),
        (STAMP.isoformat(), None, {"items": [], "reference_currencies": ["USD"]}, "invalid"),
    ],
)
def test_invalid_ledger_evidence_stops_cash_replay(tmp_path, stamp, previous, sidecar, reason):
    path = tmp_path / "cash.csv"
    path.write_text(HEADER + DEPOSIT)
    api = tmp_path / "cash.json"
    api.write_text(json.dumps(sidecar))
    old = f"Date,ObservedAt,ValuationSource\n2026-01-05,{previous},broker_native\n"
    with pytest.raises(HistoricalNavError, match=reason):
        reconstruct_historical_nav(
            export_path=path,
            account={**ACCOUNT, "fetched_at": stamp},
            previous_nav=old.encode() if previous else None,
            cash_transactions_path=api if sidecar is not None else None,
        )


@pytest.mark.parametrize("shares", [0, Decimal("0.000000001")])
def test_negligible_shares_and_zero_cost_have_no_unit_basis_or_recovery_ratio(shares):
    campaign = Campaign("AAA", "Alpha", pd.Timestamp(STAMP), distributions=0.01)
    metrics = calculate_diluted_cost(campaign, shares)
    assert metrics.diluted_cost_gbp == Decimal("-0.01")
    assert metrics.diluted_cost_per_share_gbp is None
    assert metrics.capital_recovery_ratio is None


@pytest.mark.parametrize(
    ("amount", "places", "expected"),
    [
        ("-0.00", 0, "0"),
        ("0", 1, "0.0"),
        ("13", 0, "13"),
        ("-13", 1, "-13.0"),
        ("13.000", 0, "13"),
        ("0.04", 3, "0.040"),
        ("-1.02000", 2, "-1.02"),
        ("1.23456789100", 8, "1.234567891"),
    ],
)
def test_broker_format_preserves_sign_and_significant_fraction(amount, places, expected):
    assert format_broker_decimal(Decimal(amount), min_decimals=places) == expected


def test_broker_numbers_preserve_grouped_pence_and_canonical_zero():
    assert parse_broker_decimal(" 1,234.56 ") == Decimal("1234.56")
    assert parse_broker_decimal("-0.00").as_tuple() == Decimal(0).as_tuple()
    balanced = reconcile_broker_components("10.01", "20.02", "30.03")
    assert str(balanced.delta_gbp) == str(balanced.residual_gbp) == "0"
    assert balanced.components_gbp == balanced.total_gbp == Decimal("30.03")
    assert balanced.tolerance_gbp == Decimal("0.02")
    assert balanced.within_tolerance


def test_explicit_tolerance_basis_is_independent_of_reported_total():
    for components, delta, residual, accepted in [
        ("9.95", "-0.05", "0.05", True),
        ("10.06", "0.06", "-0.06", False),
    ]:
        result = reconcile_broker_balance(components, "10.00", tolerance_basis="-100")
        assert result.tolerance_gbp == Decimal("0.05")
        assert result.delta_gbp == Decimal(delta)
        assert result.residual_gbp == Decimal(residual)
        assert result.within_tolerance is accepted


@pytest.mark.parametrize(
    ("raw", "reason"),
    [(None, "missing numeric"), ("n/a", "invalid numeric"), (float("inf"), "non-finite")],
)
def test_bad_numeric_input_reports_reason_and_default_field(raw, reason):
    with pytest.raises(ValueError, match=f"^{reason} value"):
        parse_broker_decimal(raw)


@pytest.mark.parametrize(
    ("read", "field"),
    [
        (lambda: reconcile_broker_components(None, 1, 1), "cash"),
        (lambda: reconcile_broker_components(1, None, 1), "invested"),
        (lambda: reconcile_broker_balance(None, 1), "components"),
        (lambda: reconcile_broker_balance(1, None), "total"),
        (lambda: reconcile_broker_balance(1, 1, tolerance_basis=""), "tolerance basis"),
        (lambda: broker_balance_tolerance(None), "tolerance basis"),
    ],
)
def test_reconciliation_identifies_the_missing_component(read, field):
    with pytest.raises(ValueError, match=f"^missing numeric {field}$"):
        read()
