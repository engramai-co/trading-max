from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from services.api.tests.independent_money_ledger import (
    DailyValuation,
    _convert_row_total_to_gbp,
    aggregate_household_daily,
    replay_cfd_csvs,
    replay_invest_or_isa_csv,
    verify_broker_snapshot_baseline,
)

INVEST_HEADER = (
    "Action,Time (UTC),ISIN,Ticker,Name,No. of shares,Price / share,"
    "Currency (Price / share),Exchange rate,Total,Currency (Total),ID\n"
)
INVEST_MERCHANT_HEADER = (
    "Action,Time (UTC),ISIN,Ticker,Name,No. of shares,Price / share,"
    "Currency (Price / share),Exchange rate,Total,Currency (Total),"
    "Merchant name,Merchant category,ID\n"
)
CFD_HEADER = (
    "Record Type,Date (UTC),Account currency,Transaction ID,"
    "Transaction type,Amount (account currency),Info\n"
)


def test_independent_ledger_has_zero_production_imports() -> None:
    import ast
    import sys
    from pathlib import Path

    source = (Path(__file__).resolve().parent / "independent_money_ledger.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".", 1)[0])
    assert imported_roots <= sys.stdlib_module_names
    assert "trading_max" not in imported_roots
    assert "services" not in imported_roots


def test_independent_ledger_handles_deposit_only_both_headers() -> None:
    full_csv = (
        INVEST_HEADER
        + "Deposit,2026-11-02 10:00:00,,,,,,,,17.00,GBP,DEP-1\n"
        + "Deposit,2026-11-03 10:00:00,,,,,,,,23.00,GBP,DEP-2\n"
    )
    cash_only_csv = (
        "Action,Time (UTC),Total,Currency (Total),ID\n"
        "Deposit,2026-11-02 10:00:00,17.00,GBP,DEP-1\n"
        "Deposit,2026-11-03 10:00:00,23.00,GBP,DEP-2\n"
    )
    as_of = datetime(2026, 11, 5, 16, 0, tzinfo=UTC)
    for csv_text in (full_csv, cash_only_csv):
        result = replay_invest_or_isa_csv([csv_text], as_of=as_of)
        assert result.cash_gbp == Decimal("40.00")
        assert result.positions == {}
        assert result.market_value_gbp == Decimal("0")
        assert result.nav_gbp == Decimal("40.00")
        assert result.external_flow_gbp == Decimal("40.00")
        assert result.performance_eligible is True
        assert result.twr == Decimal("0")


def test_independent_ledger_point_in_time_fx_rejects_future_backfill() -> None:
    csv_text = (
        INVEST_HEADER
        + "Deposit,2025-12-25 10:00:00,,,,,,,,100.00,USD,DEP-USD\n"
        + "Market buy,2025-12-29 15:00:00,US0000000001,AAA,Alpha,1,100.00,USD,1,100.00,USD,BUY-1\n"
    )
    as_of = datetime(2025, 12, 30, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2025, 12, 29): Decimal("100"),
            date(2025, 12, 30): Decimal("100"),
        }
    }
    # Case 1: prior quote Dec 24 = 1.25 exists; changing Dec 29 future FX must NOT alter Dec 25 flow
    fx_a = {"USD": {date(2025, 12, 24): Decimal("1.25"), date(2025, 12, 29): Decimal("1.50")}}
    fx_b = {"USD": {date(2025, 12, 24): Decimal("1.25"), date(2025, 12, 29): Decimal("2.00")}}
    res_a = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "USD"},
        fx_rates_per_gbp=fx_a,
    )
    res_b = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "USD"},
        fx_rates_per_gbp=fx_b,
    )
    assert res_a.daily[0].external_flow_gbp == Decimal("80.00")
    assert res_b.daily[0].external_flow_gbp == Decimal("80.00")
    assert res_a.daily[0].nav_gbp == Decimal("80.00")
    assert res_b.daily[0].nav_gbp == Decimal("80.00")

    # Case 2: NO prior quote before Dec 25 -> cannot backfill from Dec 29
    fx_future_only = {"USD": {date(2025, 12, 29): Decimal("1.50")}}
    res_missing = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "USD"},
        fx_rates_per_gbp=fx_future_only,
    )
    assert res_missing.performance_eligible is False
    assert res_missing.missing_fx_events


def test_independent_ledger_detects_negative_positions_and_unknown_actions() -> None:
    oversell_csv = (
        INVEST_HEADER
        + "Deposit,2026-01-02 09:00:00,,,,,,,,1000.00,GBP,D1\n"
        + "Market buy,2026-01-03 10:00:00,US0000000001,AAA,Alpha,10,100.00,GBP,1,1000.00,GBP,B1\n"
        + "Market sell,2026-01-05 10:00:00,US0000000001,AAA,Alpha,15,100.00,GBP,1,1500.00,GBP,S1\n"
    )
    over = replay_invest_or_isa_csv(
        [oversell_csv],
        as_of=datetime(2026, 1, 6, 20, 0, tzinfo=UTC),
        prices_native={"isin:US0000000001": {date(2026, 1, 3): Decimal("100")}},
    )
    assert over.has_unsourced_negative_position is True
    assert over.performance_eligible is False
    assert over.realized_net_gbp is None

    unknown_cash_csv = (
        INVEST_HEADER
        + "Deposit,2026-01-02 09:00:00,,,,,,,,400.00,GBP,D1\n"
        + "Market buy,2026-01-03 10:00:00,US0000000001,AAA,Alpha,4,100.00,GBP,1,400.00,GBP,B1\n"
        + "Synthetic cash bonus,2026-01-05 10:00:00,,,,,,,,50.00,GBP,U1\n"
    )
    unk = replay_invest_or_isa_csv(
        [unknown_cash_csv],
        as_of=datetime(2026, 1, 6, 20, 0, tzinfo=UTC),
        prices_native={"isin:US0000000001": {date(2026, 1, 3): Decimal("100")}},
    )
    assert unk.cash_gbp == Decimal("50.00")
    assert unk.nav_gbp == Decimal("450.00")
    assert unk.performance_eligible is False
    assert unk.unmapped_actions == ["Synthetic cash bonus"]


def test_independent_cfd_ledger_normalizes_decimals_and_preserves_multiplicity() -> None:
    f1 = CFD_HEADER + "Transaction,2026-01-02T00:00:00Z,GBP,,Deposit,10,\n"
    f2 = CFD_HEADER + "Transaction,2026-01-02T00:00:00Z,GBP,,Deposit,10.00,\n"
    cross = replay_cfd_csvs([f1, f2])
    assert cross.unique_events == 1
    assert cross.account_cash_flow_gbp == Decimal("10")
    assert cross.realised_cash_equity_proxy_gbp == Decimal("10")

    same_file_twins = (
        CFD_HEADER
        + "Transaction,2026-01-02T00:00:00Z,GBP,,Deposit,50.00,\n"
        + "Transaction,2026-01-02T00:00:00Z,GBP,,Deposit,50.00,\n"
    )
    twins = replay_cfd_csvs([same_file_twins])
    assert twins.unique_events == 2
    assert twins.same_file_ambiguous_duplicates == 1
    assert twins.account_cash_flow_gbp == Decimal("100.00")

    distinct_amounts = (
        CFD_HEADER
        + "Transaction,2026-01-02T00:00:00Z,GBP,,Deposit,10.00,\n"
        + "Transaction,2026-01-02T00:00:00Z,GBP,,Deposit,25.00,\n"
    )
    diff = replay_cfd_csvs([distinct_amounts])
    assert diff.unique_events == 2
    assert diff.account_cash_flow_gbp == Decimal("35.00")


def test_independent_household_aggregator_flags_stale_mismatch() -> None:
    invest = replay_invest_or_isa_csv(
        [
            INVEST_HEADER
            + "Deposit,2026-11-02 09:00:00,,,,,,,,1000.00,GBP,D1\n"
            + "Withdrawal,2026-11-03 09:00:00,,,,,,,,-200.00,GBP,W1\n"
        ],
        as_of=datetime(2026, 11, 3, 20, 0, tzinfo=UTC),
    )
    isa = replay_invest_or_isa_csv(
        [INVEST_HEADER + "Deposit,2026-11-02 09:00:00,,,,,,,,500.00,GBP,D2\n"],
        as_of=datetime(2026, 11, 2, 20, 0, tzinfo=UTC),
    )
    combined = aggregate_household_daily(invest_rows=invest.daily, isa_rows=isa.daily)
    assert combined[0].date == date(2026, 11, 2)
    assert combined[0].total == Decimal("1500.00")
    assert combined[0].aligned is True
    assert combined[1].date == date(2026, 11, 3)
    assert combined[1].aligned is False
    assert combined[1].total == Decimal("1500.00")
    assert combined[1].total_net_contributions == Decimal("1500.00")
    assert combined[1].flow_status == "unverified"

    first_sync_isa_missing = aggregate_household_daily(
        invest_rows=invest.daily,
        isa_rows=[],
        expected_accounts=("invest", "isa"),
    )
    assert first_sync_isa_missing[0].aligned is False
    assert first_sync_isa_missing[0].total is None
    assert first_sync_isa_missing[0].total_net_contributions is None
    assert first_sync_isa_missing[0].flow_status == "unverified"


def test_independent_ledger_broker_settlement_fx_gbp_and_gbp_pence() -> None:
    for quote_ccy, rate in (("GBP", "0.8"), ("GBp", "80"), ("GBX", "80")):
        row = {
            "Currency (Price / share)": quote_ccy,
            "Currency (Total)": "USD",
            "Exchange rate": rate,
        }
        ccy, gbp = _convert_row_total_to_gbp(
            row,
            datetime(2026, 1, 5, 12, 0, tzinfo=UTC),
            Decimal("100.00"),
            {"USD": {date(2026, 1, 5): Decimal("1.50")}},
            max_fx_age_days=7,
        )
        assert ccy == "USD"
        assert gbp == Decimal("80.00")

    csv_text = (
        INVEST_HEADER
        + "Deposit,2026-01-02 09:00:00,,,,,,,,100.00,USD,D1\n"
        + "Market buy,2026-01-05 12:00:00,US0000000001,AAA,Alpha,1,8000,GBp,80,100.00,USD,B1\n"
        + "Market sell,2026-01-06 12:00:00,US0000000001,AAA,Alpha,1,90.00,GBP,1,90.00,GBP,S1\n"
    )
    res = replay_invest_or_isa_csv(
        [csv_text],
        as_of=datetime(2026, 1, 6, 20, 0, tzinfo=UTC),
        prices_native={"isin:US0000000001": {date(2026, 1, 5): Decimal("80")}},
        price_currencies={"isin:US0000000001": "GBP"},
        fx_rates_per_gbp={
            "USD": {
                date(2026, 1, 2): Decimal("1.25"),
                date(2026, 1, 5): Decimal("1.50"),
            }
        },
    )
    assert res.closed_campaigns[0].buy_cash_gbp == Decimal("80.00")
    assert res.closed_campaigns[0].sell_cash_gbp == Decimal("90.00")
    assert res.realized_net_gbp == Decimal("10.00")


def test_independent_ledger_unpriced_position_keeps_cash_and_flags_nav_and_twr() -> None:
    csv_text = (
        INVEST_HEADER
        + "Deposit,2026-01-02 09:00:00,,,,,,,,100.00,GBP,D1\n"
        + "Market buy,2026-01-05 10:00:00,US0000000099,ZZZ,Unpriced,1,100.00,GBP,1,100.00,GBP,B1\n"
    )
    as_of = datetime(2026, 1, 5, 20, 0, tzinfo=UTC)
    unpriced = replay_invest_or_isa_csv([csv_text], as_of=as_of)
    assert unpriced.daily[0].cash_gbp == Decimal("100.00")
    assert unpriced.daily[0].nav_gbp == Decimal("100.00")
    assert unpriced.daily[0].performance_eligible is True
    assert unpriced.daily[1].cash_gbp == Decimal("0.00")
    assert unpriced.daily[1].cash_available is True
    assert unpriced.daily[1].market_value_gbp is None
    assert unpriced.daily[1].market_value_available is False
    assert unpriced.daily[1].nav_gbp is None
    assert unpriced.daily[1].performance_eligible is False
    assert unpriced.cash_gbp == Decimal("0.00")
    assert unpriced.market_value_gbp is None
    assert unpriced.nav_gbp is None
    assert unpriced.performance_eligible is False
    assert unpriced.twr is None
    assert unpriced.missing_price_events == [(date(2026, 1, 5), "isin:US0000000099")]

    priced = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native={"isin:US0000000099": {date(2026, 1, 5): Decimal("105.00")}},
        price_currencies={"isin:US0000000099": "GBP"},
    )
    assert priced.cash_gbp == Decimal("0.00")
    assert priced.market_value_gbp == Decimal("105.00")
    assert priced.nav_gbp == Decimal("105.00")
    assert priced.performance_eligible is True
    assert priced.twr == Decimal("0.05")


def test_independent_ledger_isolates_unknown_action_without_erasing_prior_return() -> None:
    csv_text = (
        INVEST_HEADER
        + "Deposit,2026-01-02 09:00:00,,,,,,,,400.00,GBP,D1\n"
        + "Market buy,2026-01-02 10:00:00,US0000000001,AAA,Alpha,4,100.00,GBP,1,400.00,GBP,B1\n"
        + "Dividend (Synthetic unknown),2026-01-06 10:00:00,US0000000001,AAA,Alpha,4,0.50,GBP,,2.00,GBP,U1\n"
    )
    prices = {
        "isin:US0000000001": {
            date(2026, 1, 2): Decimal("100.00"),
            date(2026, 1, 5): Decimal("110.00"),
            date(2026, 1, 6): Decimal("110.00"),
            date(2026, 1, 7): Decimal("121.00"),
        }
    }
    res = replay_invest_or_isa_csv(
        [csv_text],
        as_of=datetime(2026, 1, 7, 20, 0, tzinfo=UTC),
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    assert [d.date for d in res.daily] == [
        date(2026, 1, 2),
        date(2026, 1, 5),
        date(2026, 1, 6),
        date(2026, 1, 7),
    ]
    assert res.daily[1].performance_eligible is True
    assert res.daily[1].daily_return == Decimal("0.10")
    assert res.daily[1].twr_wealth == Decimal("1.10")

    assert res.daily[2].performance_eligible is False
    assert res.daily[2].daily_return is None
    assert res.daily[2].twr_wealth is None
    assert res.daily[2].cash_gbp == Decimal("2.00")

    assert res.daily[3].performance_eligible is True
    assert res.daily[3].daily_return == Decimal("44") / Decimal("442")
    assert res.daily[3].twr_wealth is None

    assert res.performance_eligible is False
    assert res.twr is None
    assert res.cash_gbp == Decimal("2.00")
    assert res.positions == {"isin:US0000000001": Decimal("4")}
    assert res.nav_gbp == Decimal("486.00")


def test_independent_ledger_return_of_capital_reduces_cost_and_preserves_realized_pnl() -> None:
    partial_csv = (
        INVEST_HEADER
        + "Deposit,2026-01-02 09:00:00,,,,,,,,100.00,GBP,D1\n"
        + "Market buy,2026-01-03 10:00:00,US0000000001,AAA,Alpha,10,10.00,GBP,1,100.00,GBP,B1\n"
        + "Dividend (Return of capital),2026-01-05 10:00:00,US0000000001,AAA,Alpha,10,1.00,GBP,,10.00,GBP,R1\n"
        + "Market sell,2026-01-06 10:00:00,US0000000001,AAA,Alpha,5,9.00,GBP,1,45.00,GBP,S1\n"
    )
    prices = {"isin:US0000000001": {date(2026, 1, 6): Decimal("9.00")}}
    partial = replay_invest_or_isa_csv(
        [partial_csv],
        as_of=datetime(2026, 1, 6, 20, 0, tzinfo=UTC),
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    assert partial.cash_gbp == Decimal("55.00")
    assert partial.market_value_gbp == Decimal("45.00")
    assert partial.nav_gbp == Decimal("100.00")
    assert partial.capital_return_gbp == Decimal("10.00")
    assert partial.open_cost_basis_gbp["isin:US0000000001"] == Decimal("45.00")
    assert partial.open_realized_price_pnl_gbp == Decimal("0.00")

    closed_csv = (
        partial_csv
        + "Market sell,2026-01-07 10:00:00,US0000000001,AAA,Alpha,5,9.00,GBP,1,45.00,GBP,S2\n"
    )
    closed = replay_invest_or_isa_csv(
        [closed_csv],
        as_of=datetime(2026, 1, 7, 20, 0, tzinfo=UTC),
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    assert closed.closed_campaigns[0].capital_returns_gbp == Decimal("10.00")
    assert closed.closed_campaigns[0].distributions_gbp == Decimal("0")
    assert closed.closed_campaigns[0].realized_net_gbp == Decimal("0.00")
    assert closed.realized_net_gbp == Decimal("0.00")


def test_independent_ledger_preserves_merchant_and_ignores_renamed_security_name() -> None:
    export_a = (
        INVEST_MERCHANT_HEADER
        + "Deposit,2026-01-02 09:00:00,,,,,,,,100.00,GBP,,,D1\n"
        + "Card debit,2026-01-03 10:00:00,,,,,,,,-10.00,GBP,Cafe A,Dining,\n"
        + "Market buy,2026-01-04 10:00:00,US0000000001,AAA,Alpha Corp,1,50.00,GBP,1,50.00,GBP,,,\n"
    )
    export_b = (
        INVEST_MERCHANT_HEADER
        + "Card debit,2026-01-03 10:00:00,,,,,,,,-10.00,GBP,Shop B,Retail,\n"
        + "Market buy,2026-01-04 10:00:00,US0000000001,AAA,Alpha Corporation,1,50.00,GBP,1,50.00,GBP,,,\n"
    )
    res = replay_invest_or_isa_csv(
        [export_a, export_b],
        as_of=datetime(2026, 1, 5, 20, 0, tzinfo=UTC),
        prices_native={"isin:US0000000001": {date(2026, 1, 4): Decimal("50.00")}},
        price_currencies={"isin:US0000000001": "GBP"},
    )
    assert res.positions == {"isin:US0000000001": Decimal("1")}
    assert res.cash_gbp == Decimal("30.00")
    assert res.external_flow_gbp == Decimal("80.00")


def test_independent_household_aggregator_keeps_missing_fx_flow_unverified_after_valuation_recovers() -> (
    None
):
    invest_csv = INVEST_HEADER + "Deposit,2026-01-05 09:00:00,,,,,,,,100.00,GBP,D-GBP\n"
    isa_csv = INVEST_HEADER + "Deposit,2026-01-05 09:00:00,,,,,,,,100.00,USD,D-USD\n"
    as_of = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)

    invest = replay_invest_or_isa_csv([invest_csv], as_of=as_of)
    isa_missing_day1_fx = replay_invest_or_isa_csv(
        [isa_csv],
        as_of=as_of,
        fx_rates_per_gbp={
            "USD": {date(2026, 1, 6): Decimal("1.25"), date(2026, 1, 7): Decimal("1.25")}
        },
    )
    combined = aggregate_household_daily(
        invest_rows=invest.daily,
        isa_rows=isa_missing_day1_fx.daily,
        expected_accounts=("invest", "isa"),
    )
    assert [row.date for row in combined] == [
        date(2026, 1, 5),
        date(2026, 1, 6),
        date(2026, 1, 7),
    ]
    # Jan 5: missing FX on ISA deposit -> valuation unavailable and flows incomplete
    assert combined[0].aligned is True
    assert combined[0].valuation_available is False
    assert combined[0].flows_complete is False
    assert combined[0].total is None
    assert combined[0].total_net_contributions is None
    assert combined[0].flow_status == "unverified"

    # Jan 6 & Jan 7: valuation recovers (£100 + £80), but cumulative net contributions stay unverified
    for row in combined[1:]:
        assert row.aligned is True
        assert row.valuation_available is True
        assert row.flows_complete is False
        assert row.invest == Decimal("100.00")
        assert row.isa == Decimal("80.00")
        assert row.total == Decimal("180.00")
        assert row.total_net_contributions is None
        assert row.flow_status == "unverified"

    # Replay with Jan 5 FX evidence restores daily_official and £180 cumulative contributions
    isa_with_day1_fx = replay_invest_or_isa_csv(
        [isa_csv],
        as_of=as_of,
        fx_rates_per_gbp={
            "USD": {
                date(2026, 1, 5): Decimal("1.25"),
                date(2026, 1, 6): Decimal("1.25"),
                date(2026, 1, 7): Decimal("1.25"),
            }
        },
    )
    restored = aggregate_household_daily(
        invest_rows=invest.daily,
        isa_rows=isa_with_day1_fx.daily,
        expected_accounts=("invest", "isa"),
    )
    for row in restored:
        assert row.aligned is True
        assert row.valuation_available is True
        assert row.flows_complete is True
        assert row.total == Decimal("180.00")
        assert row.total_net_contributions == Decimal("180.00")
        assert row.flow_status == "daily_official"


def test_independent_household_aggregator_flags_pre_start_and_internal_gaps() -> None:
    def _val(day: date, nav: str, flow: str) -> DailyValuation:
        dec_nav = Decimal(nav)
        dec_flow = Decimal(flow)
        return DailyValuation(
            date=day,
            cash_gbp=dec_nav,
            market_value_gbp=Decimal("0"),
            nav_gbp=dec_nav,
            external_flow_gbp=dec_flow,
            weighted_external_flow_gbp=dec_flow,
            daily_return=None,
            twr_wealth=None,
            performance_eligible=True,
        )

    # Case 1: explicit both accounts; ISA misses Jan 5 (pre-start) and Jan 7 (internal)
    invest_full = [
        _val(date(2026, 1, 5), "100.00", "100.00"),
        _val(date(2026, 1, 6), "100.00", "0.00"),
        _val(date(2026, 1, 7), "100.00", "0.00"),
        _val(date(2026, 1, 8), "100.00", "0.00"),
    ]
    isa_gapped = [
        _val(date(2026, 1, 6), "500.00", "500.00"),
        _val(date(2026, 1, 8), "500.00", "0.00"),
    ]
    res = aggregate_household_daily(
        invest_rows=invest_full,
        isa_rows=isa_gapped,
        expected_accounts=("invest", "isa"),
    )
    assert [r.date for r in res] == [
        date(2026, 1, 5),
        date(2026, 1, 6),
        date(2026, 1, 7),
        date(2026, 1, 8),
    ]
    # Jan 5 before ISA's first date must not be marked aligned when both accounts are required
    assert res[0].aligned is False
    assert res[0].valuation_available is False
    assert res[0].flows_complete is False
    assert res[0].total is None
    assert res[0].total_net_contributions is None
    assert res[0].flow_status == "unverified"
    # Jan 6 aligned and verified
    assert res[1].aligned is True
    assert res[1].total == Decimal("600.00")
    assert res[1].total_net_contributions == Decimal("600.00")
    assert res[1].flow_status == "daily_official"
    # Jan 7 missing internally inside ISA
    assert res[2].aligned is False
    assert res[2].valuation_available is False
    assert res[2].flows_complete is False
    assert res[2].flow_status == "unverified"
    # Jan 8 recovers alignment and valuation, while cumulative flows across the Jan 7 gap stay unverified
    assert res[3].aligned is True
    assert res[3].valuation_available is True
    assert res[3].flows_complete is False
    assert res[3].total == Decimal("600.00")
    assert res[3].total_net_contributions is None
    assert res[3].flow_status == "unverified"

    # Case 2: both tables omit the same internal business day (2026-01-06)
    invest_missing_jan6 = [
        _val(date(2026, 1, 5), "100.00", "100.00"),
        _val(date(2026, 1, 7), "100.00", "0.00"),
    ]
    isa_missing_jan6 = [
        _val(date(2026, 1, 5), "500.00", "500.00"),
        _val(date(2026, 1, 7), "500.00", "0.00"),
    ]
    both_gap = aggregate_household_daily(
        invest_rows=invest_missing_jan6,
        isa_rows=isa_missing_jan6,
        expected_accounts=("invest", "isa"),
    )
    assert [r.date for r in both_gap] == [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)]
    assert both_gap[0].flow_status == "daily_official"
    assert both_gap[1].aligned is False
    assert both_gap[1].valuation_available is False
    assert both_gap[1].flows_complete is False
    assert both_gap[1].flow_status == "unverified"
    assert both_gap[2].aligned is True
    assert both_gap[2].valuation_available is True
    assert both_gap[2].flows_complete is False
    assert both_gap[2].total_net_contributions is None
    assert both_gap[2].flow_status == "unverified"


def test_independent_broker_snapshot_baseline_verification() -> None:
    valid_payload = {
        "fetched_at_utc": "2026-01-06T20:00:00Z",
        "account_summary": {
            "currency": "GBP",
            "totalValue": "500.00",
            "cash": {"availableToTrade": "400.00", "reservedForOrders": "0.00", "inPies": "0.00"},
            "investments": {"currentValue": "100.00"},
        },
        "positions": [
            {"walletImpact": {"currency": "GBP", "currentValue": "100.00"}},
        ],
    }
    baseline = verify_broker_snapshot_baseline(valid_payload)
    assert baseline.fetched_at == datetime(2026, 1, 6, 20, 0, tzinfo=UTC)
    assert baseline.cash_gbp == Decimal("400.00")
    assert baseline.investments_gbp == Decimal("100.00")
    assert baseline.total_gbp == Decimal("500.00")

    # Layout 1: totalValue explicitly adds uninvested inPies (£400 + £10 + £100 = £510)
    pie_counted_payload = {
        "fetched_at_utc": "2026-01-06T20:00:00Z",
        "account_summary": {
            "currency": "GBP",
            "totalValue": "510.00",
            "cash": {"availableToTrade": "400.00", "reservedForOrders": "0.00", "inPies": "10.00"},
            "investments": {"currentValue": "100.00"},
        },
        "positions": [
            {"walletImpact": {"currency": "GBP", "currentValue": "100.00"}},
        ],
    }
    pie_counted = verify_broker_snapshot_baseline(pie_counted_payload)
    assert pie_counted.cash_gbp == Decimal("410.00")
    assert pie_counted.investments_gbp == Decimal("100.00")
    assert pie_counted.total_gbp == Decimal("510.00")

    # Layout 2a: totalValue omits separate inPies because it is embedded inside investments
    pie_embedded_payload = {
        "fetched_at_utc": "2026-01-06T20:00:00Z",
        "account_summary": {
            "currency": "GBP",
            "totalValue": "510.00",
            "cash": {"availableToTrade": "400.00", "reservedForOrders": "0.00", "inPies": "10.00"},
            "investments": {"currentValue": "110.00"},
        },
        "positions": [
            {"walletImpact": {"currency": "GBP", "currentValue": "100.00"}},
        ],
    }
    pie_embedded = verify_broker_snapshot_baseline(pie_embedded_payload)
    assert pie_embedded.cash_gbp == Decimal("410.00")
    assert pie_embedded.investments_gbp == Decimal("100.00")
    assert pie_embedded.total_gbp == Decimal("510.00")

    # Layout 2b: totalValue omits inPies and investments matches filled positions (£500)
    pie_omitted_payload = {
        "fetched_at_utc": "2026-01-06T20:00:00Z",
        "account_summary": {
            "currency": "GBP",
            "totalValue": "500.00",
            "cash": {"availableToTrade": "400.00", "reservedForOrders": "0.00", "inPies": "10.00"},
            "investments": {"currentValue": "100.00"},
        },
        "positions": [
            {"walletImpact": {"currency": "GBP", "currentValue": "100.00"}},
        ],
    }
    pie_omitted = verify_broker_snapshot_baseline(pie_omitted_payload)
    assert pie_omitted.cash_gbp == Decimal("400.00")
    assert pie_omitted.investments_gbp == Decimal("100.00")
    assert pie_omitted.total_gbp == Decimal("500.00")

    unreconciled = {
        **pie_counted_payload,
        "positions": [],
    }
    with pytest.raises(ValueError, match="does not reconcile"):
        verify_broker_snapshot_baseline(unreconciled)

    mismatched_total = {
        **pie_counted_payload,
        "account_summary": {
            **pie_counted_payload["account_summary"],
            "totalValue": "520.00",
        },
    }
    with pytest.raises(ValueError, match="totalValue"):
        verify_broker_snapshot_baseline(mismatched_total)
