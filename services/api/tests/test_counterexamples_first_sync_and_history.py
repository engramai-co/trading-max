"""Counterexamples for AUD-3.9 (first sync) and AUD-4.2 (empty year history backfill)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from trading_max.application.account_stages import AccountPolicyStage
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.errors import StageExecutionError
from trading_max.application.lookthrough_stages import PortfolioLookthroughStage
from trading_max.application.stages import StageResult

from services.api.tests.counterexample_harness import (
    CASH_ONLY_COLUMNS,
    FULL_INVEST_COLUMNS,
    FakeSyncClient,
    KnownDefectFailure,
    api_client,
    assert_job_succeeded_or_known_defect,
    assert_stage_succeeded,
    bdate_series,
    close_decimal,
    expect_defect,
    format_csv,
    history_loader_from_maps,
    invest_row,
    run_job_via_sqlite,
    snapshot_payload,
    wire_offline_runtime,
)
from services.api.tests.independent_money_ledger import replay_invest_or_isa_csv


@pytest.mark.parametrize(
    "columns",
    [
        pytest.param(
            FULL_INVEST_COLUMNS,
            id="full-header",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefectFailure,
                reason=(
                    "AUD-3.9: deposit-only first sync fails first in portfolio.lookthrough "
                    "(requires positive invested value) and next in accounts.nav "
                    "(reconstruct_historical_nav requires security identities)"
                ),
            ),
        ),
        pytest.param(
            CASH_ONLY_COLUMNS,
            id="cash-only-header",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefectFailure,
                reason=(
                    "AUD-3.9: cash-only broker export omitting Ticker and No. of shares fails "
                    "first in portfolio.lookthrough and next in load_transactions/accounts.nav"
                ),
            ),
        ),
    ],
)
def test_deposit_only_first_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    columns: Sequence[str],
) -> None:
    rows = [
        invest_row("Deposit", "2026-11-02 10:00:00", "17.00", rid="DEP-1"),
        invest_row("Deposit", "2026-11-03 10:00:00", "23.00", rid="DEP-2"),
    ]
    csv_text = format_csv(columns, rows)
    as_of = datetime(2026, 11, 5, 16, 0, tzinfo=UTC)
    expected = replay_invest_or_isa_csv([csv_text], as_of=as_of)

    client = FakeSyncClient(
        columns=columns,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="40.00",
            investments_gbp="0.00",
        ),
    )
    history_loader = history_loader_from_maps(
        {"GBPUSD=X": bdate_series("2026-10-15", "2026-11-05", "1.25")}
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 11, 1), date(2026, 11, 5)),
        history_floor="2026-11-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert_job_succeeded_or_known_defect(
        completed,
        defect_id="AUD-3.9",
        expected_stage_errors={
            "portfolio.lookthrough": ("look-through requires positive invested value",),
        },
    )
    with api_client(tmp_path) as api:
        dash = api.get("/v1/dashboard")
        assert dash.status_code == 200, dash.text
        body = dash.json()
        hist = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist.status_code == 200, hist.text
        nav_points = hist.json()["nav"]

    with expect_defect("AUD-3.9"):
        assert body["holdings"] == []
        acct = body["accounts"][0]
        assert expected.cash_gbp is not None
        assert expected.market_value_gbp is not None
        assert expected.nav_gbp is not None
        assert expected.external_flow_gbp is not None
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["investedGbp"], expected.market_value_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)
        assert close_decimal(acct["netExternalFlowsGbp"], expected.external_flow_gbp)
        assert expected.twr is not None
        assert close_decimal(acct["twr"], expected.twr, tol=Decimal("1e-9"))
        assert len(nav_points) == len(expected.daily)
        assert close_decimal(nav_points[-1]["invest"], expected.nav_gbp)
        assert close_decimal(
            nav_points[-1]["investNetContributionsGbp"], expected.external_flow_gbp
        )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-3.9: single valuation date on same-day deposit and buy fails first sync in "
        "accounts.nav (broker ledger does not span two valuation dates)"
    ),
)
def test_same_day_deposit_and_trade_first_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2026-11-05 10:00:00", "100.00", rid="DEP-1"),
        invest_row(
            "Market buy",
            "2026-11-05 14:30:00",
            "80.00",
            rid="BUY-1",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="80.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of_day1 = datetime(2026, 11, 5, 16, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2026, 11, 5): Decimal("81.00"),
            date(2026, 11, 6): Decimal("91.10"),
        }
    }
    expected_day1 = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of_day1,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    assert expected_day1.twr is None

    as_of_day2 = datetime(2026, 11, 6, 20, 0, tzinfo=UTC)
    expected_day2 = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of_day2,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    assert expected_day2.twr == Decimal("0.10")

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of_day1.isoformat().replace("+00:00", "Z"),
            cash_gbp="20.00",
            investments_gbp="81.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "1",
                    "current_price": "81.00",
                    "average_price": "80.00",
                    "current_value_gbp": "81.00",
                    "total_cost_gbp": "80.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    series_map: dict[str, dict[date, Decimal]] = {
        "GBPUSD=X": bdate_series("2026-10-15", "2026-11-06", "1.25"),
        "AAA.L": {date(2026, 11, 5): Decimal("81.00")},
        "AAA": {date(2026, 11, 5): Decimal("81.00")},
    }
    history_loader = history_loader_from_maps(series_map)
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 11, 1), date(2026, 11, 5)),
        history_floor="2026-11-01",
    )
    try:
        completed_day1 = run_job_via_sqlite(manager)
        assert_stage_succeeded(completed_day1, "broker.sync")
        assert_stage_succeeded(completed_day1, "portfolio.lookthrough")
        assert_job_succeeded_or_known_defect(
            completed_day1,
            defect_id="AUD-3.9",
            expected_stage_errors={"accounts.nav": ("account a:", "two valuation dates")},
        )

        with api_client(tmp_path) as api:
            dash1 = api.get("/v1/dashboard")
            assert dash1.status_code == 200, dash1.text
            body1 = dash1.json()
            acct1 = body1["accounts"][0]
            with expect_defect("AUD-3.9"):
                assert expected_day1.cash_gbp is not None
                assert expected_day1.market_value_gbp is not None
                assert expected_day1.nav_gbp is not None
                assert expected_day1.external_flow_gbp is not None
                assert close_decimal(acct1["cashGbp"], expected_day1.cash_gbp)
                assert close_decimal(acct1["investedGbp"], expected_day1.market_value_gbp)
                assert close_decimal(acct1["totalValueGbp"], expected_day1.nav_gbp)
                assert close_decimal(acct1["netExternalFlowsGbp"], expected_day1.external_flow_gbp)
                assert acct1["twr"] is None
                assert (
                    Decimal(str(body1["holdings"][0]["quantity"]))
                    == expected_day1.positions["isin:US0000000001"]
                )

        # Second valuation day: continuous history must now yield +10% TWR
        monkeypatch.setattr(
            BrokerSyncStage,
            "_window",
            staticmethod(lambda **_kw: (date(2026, 11, 1), date(2026, 11, 6))),
        )
        series_map["AAA.L"][date(2026, 11, 6)] = Decimal("91.10")
        series_map["AAA"][date(2026, 11, 6)] = Decimal("91.10")
        client._snapshot = snapshot_payload(
            fetched_at_utc=as_of_day2.isoformat().replace("+00:00", "Z"),
            cash_gbp="20.00",
            investments_gbp="91.10",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "1",
                    "current_price": "91.10",
                    "average_price": "80.00",
                    "current_value_gbp": "91.10",
                    "total_cost_gbp": "80.00",
                    "price_currency": "GBP",
                }
            ],
        )
        completed_day2 = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert completed_day2.status.value == "succeeded", completed_day2.error
    with api_client(tmp_path) as api:
        dash2 = api.get("/v1/dashboard")
        assert dash2.status_code == 200, dash2.text
        acct2 = dash2.json()["accounts"][0]
        hist2 = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist2.status_code == 200, hist2.text
        nav2 = hist2.json()["nav"]

    with expect_defect("AUD-3.9"):
        assert expected_day2.nav_gbp is not None
        assert expected_day2.twr is not None
        assert close_decimal(acct2["totalValueGbp"], expected_day2.nav_gbp)
        assert close_decimal(acct2["twr"], expected_day2.twr, tol=Decimal("1e-9"))
        assert [p["date"] for p in nav2] == ["2026-11-05", "2026-11-06"]
        assert close_decimal(nav2[-1]["invest"], expected_day2.nav_gbp)
        assert close_decimal(nav2[-1].get("investTwr"), expected_day2.twr, tol=Decimal("1e-9"))


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.2: broker sync stops backfill at the first empty annual window, omitting older "
        "closed campaigns and cash flows"
    ),
)
def test_empty_year_preserves_prior_closed_campaign_and_cash_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2023-03-01 09:00:00", "500.00", rid="D23"),
        invest_row(
            "Market buy",
            "2023-03-02 10:00:00",
            "500.00",
            rid="B23",
            isin="US0000000001",
            ticker="AAA",
            shares="5",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Market sell",
            "2023-09-01 10:00:00",
            "600.00",
            rid="S23",
            isin="US0000000001",
            ticker="AAA",
            shares="5",
            price="120.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row("Withdrawal", "2023-09-02 09:00:00", "-600.00", rid="W23"),
        # 2024 is completely empty
        invest_row("Deposit", "2026-05-01 09:00:00", "100.00", rid="D26"),
        invest_row(
            "Market buy",
            "2026-05-02 10:00:00",
            "50.00",
            rid="B26",
            isin="US0000000002",
            ticker="BBB",
            shares="1",
            price="50.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 6, 1, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": bdate_series("2023-02-01", "2026-06-01", "110.00"),
        "isin:US0000000002": {
            **bdate_series("2026-04-01", "2026-05-31", "50.00"),
            date(2026, 6, 1): Decimal("60.00"),
        },
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP", "isin:US0000000002": "GBP"},
    )

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="50.00",
            investments_gbp="60.00",
            realized_pnl="100.00",
            positions=[
                {
                    "ticker": "BBB",
                    "name": "Beta Corp",
                    "isin": "US0000000002",
                    "quantity": "1",
                    "current_price": "60.00",
                    "average_price": "50.00",
                    "current_value_gbp": "60.00",
                    "total_cost_gbp": "50.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2023-02-01", "2026-06-01", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
            "BBB.L": prices["isin:US0000000002"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2025, 6, 2), date(2026, 6, 1)),
        history_floor="2023-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert completed.status.value == "succeeded", completed.error
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()
        hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist_resp.status_code == 200, hist_resp.text
        hist = hist_resp.json()

    with expect_defect("AUD-4.2"):
        assert expected.external_flow_gbp is not None
        assert dash["accountReport"]["policy"]["a_campaign"]["closed_campaigns"] == len(
            expected.closed_campaigns
        )
        acct = dash["accounts"][0]
        assert close_decimal(acct["netExternalFlowsGbp"], expected.external_flow_gbp)
        assert hist["nav"][0]["date"] == expected.daily[0].date.isoformat()


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.2: broker sync stops at empty annual window before finding older buy of open "
        "position"
    ),
)
def test_empty_year_before_open_position_does_not_abort_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2023-03-01 09:00:00", "100.00", rid="D23"),
        invest_row(
            "Market buy",
            "2023-03-02 10:00:00",
            "100.00",
            rid="B23",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        # 2024 is completely empty
        invest_row("Deposit", "2026-05-01 09:00:00", "50.00", rid="D26"),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 6, 1, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            **bdate_series("2023-02-01", "2026-05-31", "100.00"),
            date(2026, 6, 1): Decimal("120.00"),
        }
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="50.00",
            investments_gbp="120.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "1",
                    "current_price": "120.00",
                    "average_price": "100.00",
                    "current_value_gbp": "120.00",
                    "total_cost_gbp": "100.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2023-02-01", "2026-06-01", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2025, 6, 2), date(2026, 6, 1)),
        history_floor="2023-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_job_succeeded_or_known_defect(
        completed,
        defect_id="AUD-4.2",
        expected_stage_errors={"broker.sync": ("invest:", "strict broker reconciliation failed")},
    )
    with api_client(tmp_path) as api:
        dash = api.get("/v1/dashboard")
        assert dash.status_code == 200, dash.text
        acct = dash.json()["accounts"][0]
        hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist_resp.status_code == 200, hist_resp.text
        hist = hist_resp.json()

    with expect_defect("AUD-4.2"):
        assert expected.cash_gbp is not None
        assert expected.market_value_gbp is not None
        assert expected.nav_gbp is not None
        assert expected.external_flow_gbp is not None
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["investedGbp"], expected.market_value_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)
        assert close_decimal(acct["netExternalFlowsGbp"], expected.external_flow_gbp)
        assert hist["nav"][0]["date"] == expected.daily[0].date.isoformat()


def test_deposit_only_unrelated_stage_error_fails_loudly_not_xfail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: an unrelated accounts.policy failure must FAIL rather than XFAIL."""
    rows = [
        invest_row("Deposit", "2026-11-02 10:00:00", "17.00", rid="DEP-1"),
        invest_row("Deposit", "2026-11-03 10:00:00", "23.00", rid="DEP-2"),
    ]
    as_of = datetime(2026, 11, 5, 16, 0, tzinfo=UTC)
    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="40.00",
            investments_gbp="0.00",
        ),
    )
    history_loader = history_loader_from_maps(
        {"GBPUSD=X": bdate_series("2026-10-15", "2026-11-05", "1.25")}
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 11, 1), date(2026, 11, 5)),
        history_floor="2026-11-01",
    )
    monkeypatch.setattr(PortfolioLookthroughStage, "run", lambda _self, _ctx: StageResult())

    def fail_policy(_self: object, _ctx: object) -> StageResult:
        raise StageExecutionError("account.io_error", "synthetic policy disk read failure")

    monkeypatch.setattr(AccountPolicyStage, "run", fail_policy)
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    with pytest.raises(AssertionError, match="unexpected job failure stages") as exc_info:
        assert_job_succeeded_or_known_defect(
            completed,
            defect_id="AUD-3.9",
            expected_stage_errors={
                "portfolio.lookthrough": ("look-through requires positive invested value",),
            },
        )
    assert not isinstance(exc_info.value, KnownDefectFailure)
