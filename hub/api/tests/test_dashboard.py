from __future__ import annotations

import json
from pathlib import Path

import pytest
from trading_max.analytics.day_attribution import update_day_attribution
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.dashboard import build_dashboard_data, risk_metrics
from trading_max_api.dashboard_models import (
    DashboardResponse,
    ReviewStrategyMetrics,
    ValuationScenarioResult,
)
from trading_max_api.projections.nav import (
    latest_daily_return,
    latest_twr,
    nav_series,
)
from trading_max_api.projections.research import (
    option_rows,
    technical_rows,
    valuation_rows,
)


def test_existing_snapshot_risk_ratios_keep_their_values() -> None:
    legacy = {"sharpe_sonia": 0.5, "sortino_sonia": 0.7}
    expected = {"sharpe": 0.5, "sortino": 0.7}
    assert risk_metrics(legacy) == risk_metrics(expected)
    assert ReviewStrategyMetrics.model_validate(legacy).model_dump(exclude_unset=True) == expected


@pytest.mark.parametrize("reason", ["missing_dated_cash_events", "ambiguous_observation_time"])
def test_explicitly_ineligible_nav_cannot_recreate_returns_or_money_pnl(reason: str) -> None:
    header = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,WeightedExternalFlowGBP,"
        "DailyReturn,TWRWealth,Drawdown,PerformanceStatus\n"
    )
    invest = (
        header
        + "2026-01-09,100,100,100,,1,0,eligible\n"
        + f"2026-01-12,100,100,50,,,,{reason}\n"
        + "2026-01-13,200,0,0,1,2,0,eligible\n"
    )
    isa = (
        header
        + "2026-01-09,50,50,50,,1,0,eligible\n"
        + "2026-01-12,55,0,0,0.1,1.1,0,eligible\n"
        + "2026-01-13,55,0,0,0,1.1,0,eligible\n"
    )
    series = nav_series(invest, isa)
    assert series[-1]["total"] == 255
    assert series[-1]["isaTwr"] == pytest.approx(0.1)
    assert series[-1]["isaNetPnlGbp"] == 5
    for point in series[1:]:
        assert point["flowStatus"] == "unverified"
        for field in ("investTwr", "investDrawdown", "totalTwr", "totalDrawdown"):
            assert point[field] is None
        for scope in ("invest", "total", "household"):
            for suffix in ("NetContributionsGbp", "NetPnlGbp", "PnlDrawdownGbp"):
                assert point[f"{scope}{suffix}"] is None
    assert latest_daily_return(invest) is None
    assert latest_twr(invest) is None
    assert latest_twr(isa) == pytest.approx(0.1)


def test_unmapped_action_breaks_cumulative_returns_but_later_daily_returns_resume() -> None:
    invest = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,DailyReturn,TWRWealth,PerformanceStatus\n"
        "2026-01-09,100,100,,,eligible\n"
        "2026-01-12,110,0,0.10,1.10,eligible\n"
        "2026-01-13,120,,,,unmapped_action\n"
    )
    assert latest_daily_return(invest) is None
    invest += "2026-01-14,126,0,0.05,,eligible\n"
    isa = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,DailyReturn,TWRWealth,PerformanceStatus\n"
        "2026-01-12,100,100,,,eligible\n"
        "2026-01-13,110,0,0.10,1.10,eligible\n"
        "2026-01-14,110,0,0,1.10,eligible\n"
    )
    series = nav_series(invest, isa, include_daily_returns=True)
    assert series[-2]["isaDailyReturn"] == 0.10
    assert series[-2]["isaTwr"] == pytest.approx(0.10)
    assert series[-2].get("investDailyReturn") is None
    assert series[-2]["totalDailyReturn"] is None
    assert series[-1]["flowStatus"] == "daily_official"
    assert series[-1]["investDailyReturn"] == 0.05
    assert series[-1]["totalDailyReturn"] == pytest.approx(6 / 230)
    assert series[-1]["totalTwr"] is None
    assert series[-1]["totalDrawdown"] is None
    assert latest_daily_return(invest) == 0.05
    assert latest_twr(invest) is None


def test_analyst_fallback_valuation_scenario_allows_missing_dcf_inputs() -> None:
    scenario = ValuationScenarioResult.model_validate(
        {
            "method": "analyst-fallback",
            "value": 300.0,
            "value10": 300.0,
        }
    )

    assert scenario.value == 300.0
    assert scenario.value10 == 300.0
    assert scenario.revenue_cagr is None
    assert scenario.target_fcf_margin is None
    assert scenario.discount_rate is None
    assert scenario.exit_fcf_multiple is None
    assert scenario.share_cagr is None
    assert scenario.gordon_multiple is None


def test_missing_cfd_conversion_does_not_zero_or_carry_forward_money() -> None:
    invest = "Date,SyntheticNAVGBP,ExternalFlowGBP\n2026-01-02,100,100\n2026-01-05,110,0\n2026-01-06,120,0\n"
    cfd = (
        "Date,RealisedCashEquityProxyGBP,CumulativeAccountCashFlowGBP,"
        "CumulativeHouseholdExternalFlowGBP,CumulativeInternalTransferCounterflowGBP,"
        "CumulativeRealisedPnLGBP\n"
        "2026-01-02,20,15,15,0,5\n"
        "2026-01-05,,,,,\n"
    )
    rows = nav_series(invest, "Date,SyntheticNAVGBP\n", cfd)
    assert rows[0]["household"] == 120
    assert rows[0]["householdNetPnlGbp"] == 5
    for row in rows[1:]:
        assert row["total"] in (110, 120)
        assert row["totalNetPnlGbp"] in (10, 20)
        for key in (
            "cfd",
            "cfdNetContributionsGbp",
            "cfdNetPnlGbp",
            "household",
            "householdNetContributionsGbp",
            "householdNetPnlGbp",
            "householdPnlDrawdownGbp",
        ):
            assert row[key] is None


def test_unavailable_converted_money_survives_the_dashboard_contract(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    synthetic_path = report / "yahoo_nav" / "synthetic_nav_metrics.json"
    synthetic = json.loads(synthetic_path.read_text())
    synthetic["C"] = {
        "ending_nav_gbp": None,
        "net_external_flows_gbp": None,
        "realized_profit_loss_gbp": None,
        "period_net_gbp": 999,
        "reconciliation_gap_gbp": None,
        "closed_positions": 2,
        "overnight_charges_gbp": None,
        "max_drawdown_gbp": None,
        "reconciliation_status": "fx_unavailable",
    }
    synthetic_path.write_text(json.dumps(synthetic))
    policy_path = report / "policy_metrics.json"
    policy = json.loads(policy_path.read_text())
    policy["a_campaign"] = {
        "status": "unavailable",
        "win_rate": None,
        "payoff": None,
        "profit_factor": None,
        "expectancy": None,
    }
    for row in policy["b_policy"]:
        row.update(realized_net=None, gross_turnover=None)
    policy_path.write_text(json.dumps(policy))
    store = ArtifactStore(tmp_path / "runtime")
    payload = build_dashboard_data(store, typed_fixture(research_root, store))
    validated = DashboardResponse.model_validate(payload)
    assert validated.total_value_gbp == 2000
    assert validated.household_total_value_gbp is None
    assert validated.cfd.closed_positions == 2
    assert validated.cfd.ending_value_gbp is None
    assert validated.cfd.realized_pnl_gbp is None
    assert validated.accounts[-1].capital_delta_gbp is None
    assert validated.policy.win_rate is None
    assert validated.policy.isa_buckets[0].realized_net is None
    assert validated.policy.isa_buckets[0].turnover is None


def test_dashboard_contract_is_built_from_snapshot(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    manifest = typed_fixture(research_root, store)
    payload = build_dashboard_data(store, manifest)

    assert payload["totalValueGbp"] == 2000
    assert payload["holdings"][0]["ticker"] == "BE"
    assert payload["holdings"][0]["listingMarket"] is None
    assert payload["holdings"][0]["dilutedCostGbp"] == 321.85
    assert payload["holdings"][0]["dilutedCostPerShareGbp"] == 64.37
    assert payload["holdings"][0]["dilutedCostPerShareNative"] == pytest.approx(83.681)
    assert payload["holdings"][0]["dilutedCostCurrency"] == "USD"
    assert payload["holdings"][0]["snapshotFxRateNativePerGbp"] == pytest.approx(1.3)
    assert payload["holdings"][0]["fxImpactGbp"] == -7.5
    assert payload["holdings"][0]["allocationPct"] == 0.5
    assert payload["accounts"][0]["twr"] == pytest.approx(0.02)
    assert payload["accountAnalysis"]["A"]["period_net"] == 42.0
    assert payload["accountReport"]["policy"]["a_campaign"]["win_rate"] == 0.5
    assert payload["accountReport"]["capitalRecovery"] is None
    assert payload["technical"][0]["ticker"] == "BE"
    assert "priceSeries" not in payload["technical"][0]
    assert payload["valuations"][0]["ev5Upside"] == pytest.approx(0.1)
    assert payload["lookthrough"]["available"] is True
    assert payload["lookthrough"]["positions"][0]["ticker"] == "BE"
    assert payload["lookthrough"]["industryAllocation"][0]["industry"] == "Industrials"
    assert payload["lookthrough"]["gicsCoveragePct"] == 0.0
    assert payload["lookthrough"]["gicsSubIndustryAllocation"] == []
    assert payload["nav"][-1]["totalTwr"] is not None
    assert payload["intradayNav"] == []
    assert "archive" not in payload
    assert "artifacts" not in payload


@pytest.mark.parametrize("history_key", ["intraday_anchors", "valuation_history"])
def test_dashboard_exposes_intraday_value_anchors_separately_without_fake_twr(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    history_key: str,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    previous = store.immutable_snapshots.latest()
    assert previous is not None
    anchor = store.immutable_artifacts.put_json(
        key=f"account/nav/{history_key}.json",
        payload={
            "schema_version": 1,
            "generated_at": "2026-08-01T20:20:00Z",
            "interval_seconds": 600,
            "retention_days": 14,
            "points": [
                {
                    "observed_at": "2026-08-01T20:10:00Z",
                    "source": "reconstructed",
                    "cadence_seconds": 600,
                    "price_cadence_seconds": 3600,
                    "bucket_at": "2026-08-01T20:10:00Z",
                    "invest_value_gbp": 1210,
                    "isa_value_gbp": 805,
                    "total_value_gbp": 2015,
                    "invest_cash_gbp": 200,
                    "isa_cash_gbp": 100,
                    "external_flow_gbp": None,
                    "flow_status": "unverified",
                    "source_artifact_ids": [],
                },
                {
                    "observed_at": "2026-08-01T20:20:00Z",
                    "bucket_at": "2026-08-01T20:20:00Z",
                    "invest_value_gbp": 1220,
                    "isa_value_gbp": 810,
                    "total_value_gbp": 2030,
                    "invest_cash_gbp": 200,
                    "isa_cash_gbp": 100,
                    "external_flow_gbp": None,
                    "flow_status": "unverified",
                    "source_artifact_ids": [],
                },
            ],
        },
        kind="intraday_nav",
        producer_version="test",
    )
    store.immutable_snapshots.publish(
        scope="intraday",
        source="test",
        artifacts=[*previous.manifest.artifacts, anchor],
    )

    payload = build_dashboard_data(store)
    assert all(point["intraday"] is False for point in payload["nav"])
    intraday = payload["intradayNav"]
    assert len(intraday) == 2
    assert intraday[-1]["total"] == 2030
    assert intraday[-1]["totalTwr"] is None
    assert intraday[-1]["flowStatus"] == "unverified"
    assert intraday[0]["valuationSource"] == "reconstructed"
    assert intraday[0]["cadenceSeconds"] == 600
    assert intraday[0]["priceCadenceSeconds"] == 3600
    assert intraday[-1]["valuationSource"] == "broker"


def _publish_day_attribution(store: ArtifactStore, payload: dict[str, object]) -> None:
    previous = store.immutable_snapshots.latest()
    assert previous is not None
    attribution = store.immutable_artifacts.put_json(
        key="account/attribution/day.json",
        payload=payload,
        kind="account_day_attribution",
        producer_version="test",
    )
    store.immutable_snapshots.publish(
        scope="intraday",
        source="test",
        artifacts=[*previous.manifest.artifacts, attribution],
    )


def _measured_day(positions: list[tuple[str, str, str, str, str]]) -> dict[str, object]:
    """Account A's day from 07:10 to the fixture's 19:00 observation (ticker, listing,
    quantity, opening value, current value)."""

    def account(fetched_at: str, column: int) -> dict[str, object]:
        return {
            "fetched_at": fetched_at,
            "positions": [
                {
                    "ticker": row[0],
                    "broker_ticker": row[1],
                    "name": row[0],
                    "quantity": row[2],
                    "current_value_gbp": row[column],
                }
                for row in positions
            ],
        }

    opening, _ = update_day_attribution(None, {"A": account("2026-08-01T07:10:00Z", 3)})
    _, day = update_day_attribution(
        opening.model_dump(mode="json", by_alias=False),
        {"A": account("2026-08-01T19:00:00Z", 4)},
    )
    return day.model_dump(mode="json", by_alias=False)


def test_holdings_carry_the_day_change_measured_at_their_own_observation(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    _publish_day_attribution(store, _measured_day([("BE", "BE_US_EQ", "5", "960.00", "1000.00")]))

    payload = build_dashboard_data(store)
    holdings = {holding["ticker"]: holding for holding in payload["holdings"]}
    assert holdings["BE"]["dayChangeGbp"] == 40.0
    assert holdings["BE"]["dayChangePct"] == pytest.approx(40 / 960)
    assert holdings["BE"]["dayChangeDate"] == "2026-07-31"
    assert holdings["XUSE"]["dayChangeGbp"] is None
    assert holdings["XUSE"]["dayChangePct"] is None
    assert holdings["XUSE"]["dayChangeDate"] is None
    validated = DashboardResponse.model_validate(payload)
    assert validated.holdings[0].day_change_gbp == 40.0


@pytest.mark.parametrize(
    ("issuer_holdings", "named"),
    [("recorded", True), ("unavailable", True), ("unreconciled", False)],
)
def test_holdings_name_every_fund_the_look_through_met(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    issuer_holdings: str,
    named: bool,
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    lookthrough_path = report / "lookthrough_metrics.json"
    lookthrough = json.loads(lookthrough_path.read_text())
    lookthrough["positions"][0]["securityType"] = "EQUITY"
    if issuer_holdings == "recorded":
        lookthrough["fundPositions"] = [{"ticker": "XUSE", "isin": None}]
    elif issuer_holdings == "unavailable":
        lookthrough["sources"] = [
            {
                "ticker": "XUSE",
                "status": "unavailable",
                "isin": None,
                "asOf": "",
                "sourceUrl": "",
                "issuer": "",
                "holdingsCount": 0,
                "weightTotalPct": 0.0,
                "positionValueGbp": 700,
            }
        ]
    else:
        lookthrough["sources"] = []
        lookthrough["positions"].append(
            {
                "isin": None,
                "ticker": "XUSE",
                "name": "XUSE",
                "country": "Unclassified",
                "securityType": "ETF",
                "valueGbp": 700,
                "allocationPct": 0.4118,
                "directValueGbp": 700,
                "indirectValueGbp": 0,
                "etfContributors": [],
            }
        )
    lookthrough_path.write_text(json.dumps(lookthrough))
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)

    payload = build_dashboard_data(store)
    holdings = {holding["ticker"]: holding for holding in payload["holdings"]}
    assert holdings["XUSE"]["isFund"] is named
    assert holdings["BE"]["isFund"] is False
    validated = DashboardResponse.model_validate(payload)
    assert {holding.ticker: holding.is_fund for holding in validated.holdings} == {
        "BE": False,
        "XUSE": named,
    }


@pytest.mark.parametrize("recorded", [True, False])
def test_a_fund_sharing_a_ticker_does_not_make_a_company_a_fund(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    recorded: bool,
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    snapshot_path = report / "broker_snapshot_metrics.json"
    snapshot = json.loads(snapshot_path.read_text())
    snapshot["accounts"]["A"]["positions"][0]["isin"] = "US0937121079"
    snapshot_path.write_text(json.dumps(snapshot))
    lookthrough_path = report / "lookthrough_metrics.json"
    lookthrough = json.loads(lookthrough_path.read_text())
    fund = {"ticker": "BE", "isin": "IE0000000BE1"}
    if recorded:
        lookthrough["fundPositions"] = [fund]
    else:
        lookthrough["sources"] = [
            {
                **fund,
                "status": "unavailable",
                "asOf": "",
                "sourceUrl": "",
                "issuer": "",
                "holdingsCount": 0,
                "weightTotalPct": 0.0,
                "positionValueGbp": 0,
            }
        ]
    lookthrough_path.write_text(json.dumps(lookthrough))
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)

    holdings = {holding["ticker"]: holding for holding in build_dashboard_data(store)["holdings"]}
    assert holdings["BE"]["isFund"] is False


def test_two_listings_of_one_ticker_keep_their_own_day_change(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    snapshot_path = report / "broker_snapshot_metrics.json"
    snapshot = json.loads(snapshot_path.read_text())
    listing = {
        "ticker": "IAG",
        "name": "IAG",
        "price_currency": "GBP",
        "total_cost_gbp": 300,
        "unrealized_profit_loss_gbp": 0,
    }
    snapshot["accounts"]["A"]["positions"] = [
        {**listing, "broker_ticker": "IAG_US_EQ", "quantity": 10, "current_value_gbp": 42},
        {**listing, "broker_ticker": "IAGl_EQ", "quantity": 100, "current_value_gbp": 290},
    ]
    snapshot_path.write_text(json.dumps(snapshot))
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    _publish_day_attribution(
        store,
        _measured_day(
            [
                ("IAG", "IAG_US_EQ", "10", "40.00", "42.00"),
                ("IAG", "IAGl_EQ", "100", "300.00", "290.00"),
            ]
        ),
    )

    by_value = {
        holding["currentValueGbp"]: holding
        for holding in build_dashboard_data(store)["holdings"]
        if holding["ticker"] == "IAG"
    }
    assert (by_value[42]["dayChangeGbp"], by_value[290]["dayChangeGbp"]) == (2.0, -10.0)
    assert (by_value[42]["listingMarket"], by_value[290]["listingMarket"]) == ("US", "LSE")
    assert by_value[42]["dayChangePct"] == pytest.approx(2 / 40)
    assert by_value[290]["dayChangePct"] == pytest.approx(-10 / 300)


def test_holdings_read_day_attributions_written_before_instruments(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    legacy = {
        "schema_version": 1,
        "day": "2026-07-31",
        "accounts": {
            "A": {
                "since": "2026-08-01T07:10:00Z",
                "as_of": "2026-08-01T19:00:00Z",
                "contributions": [
                    {"ticker": "BE", "name": "Bloom Energy", "contribution_gbp": "40.00"}
                ],
            }
        },
    }
    _publish_day_attribution(store, legacy)

    holdings = {holding["ticker"]: holding for holding in build_dashboard_data(store)["holdings"]}
    assert holdings["BE"]["dayChangeGbp"] == 40.0
    assert holdings["BE"]["dayChangePct"] is None
    assert holdings["BE"]["dayChangeDate"] == "2026-07-31"


def test_dashboard_overlays_live_totals_and_only_reconciled_positions(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    previous = store.immutable_snapshots.latest()
    assert previous is not None
    live = store.immutable_artifacts.put_json(
        key="account/intraday/broker_values.json",
        payload={
            "schema_version": 1,
            "generated_at_utc": "2026-08-01T20:10:00Z",
            "accounts": {
                "A": {
                    "profile": "invest",
                    "fetched_at": "2026-08-01T20:10:00Z",
                    "total_value_gbp": 1300,
                    "cash_gbp": 200,
                    "investments_value_gbp": 1100,
                    "position_value_gbp": 1100,
                    "pie_cash_in_investments_gbp": 150,
                    "position_delta_gbp": 0,
                    "position_tolerance_gbp": 0.625,
                    "positions_status": "verified",
                    "checks": {"positions_match_investments": True},
                    "positions": [
                        {
                            "ticker": "BE",
                            "name": "Bloom Energy",
                            "quantity": 5,
                            "current_price": 286,
                            "price_currency": "USD",
                            "current_value_gbp": 1100,
                            "total_cost_gbp": 900,
                            "unrealized_profit_loss_gbp": 200,
                            "fx_impact_gbp": -6,
                        }
                    ],
                },
                "B": {
                    "profile": "isa",
                    "fetched_at": "2026-08-01T20:10:00Z",
                    "total_value_gbp": 850,
                    "cash_gbp": 100,
                    "investments_value_gbp": 750,
                    "position_value_gbp": 0,
                    "position_delta_gbp": -750,
                    "position_tolerance_gbp": 0.375,
                    "positions_status": "verified",
                    "checks": {"positions_match_investments": True},
                    "positions": [],
                },
            },
        },
        kind="account_intraday_value",
        producer_version="test",
    )
    store.immutable_snapshots.publish(
        scope="intraday",
        source="test",
        artifacts=[*previous.manifest.artifacts, live],
    )

    payload = build_dashboard_data(store)

    assert payload["brokerAsOf"] == "2026-08-01T20:10:00Z"
    assert payload["totalValueGbp"] == 2150
    assert payload["totalInvestedGbp"] == 1850
    assert payload["totalCashGbp"] == 300
    by_account = {account["code"]: account for account in payload["accounts"]}
    assert by_account["A"]["totalValueGbp"] == 1300
    assert by_account["B"]["totalValueGbp"] == 850
    assert by_account["A"]["asOf"] == "2026-08-01T20:10:00Z"
    by_holding = {holding["ticker"]: holding for holding in payload["holdings"]}
    assert by_holding["BE"]["currentValueGbp"] == 1100
    assert by_holding["BE"]["pnlGbp"] == 200
    assert by_holding["XUSE"]["currentValueGbp"] == 700
    from fastapi.testclient import TestClient
    from trading_max_api.app import create_app
    from trading_max_api.config import Settings

    run = store.latest_manifest().run_id
    app = create_app(Settings(data_root=store.data_root, embedded_worker=True))
    with TestClient(app) as client:
        for query in ({"detail": "summary", "run_id": run, "account": "B"}, {}):
            lens = client.get("/v2/dashboard/lens/holdings-positions", params=query).json()
            assert lens["positionAsOf"]["B"] == "2026-08-01T19:00:00Z"
            assert lens["brokerAsOf"] == "2026-08-01T20:10:00Z"
            isa = next(row for row in lens["holdings"] if row["account"] == "B")
            assert isa["currentValueGbp"] == 700
            if query:
                assert lens["totalInvestedGbp"] == 750


def test_combined_twr_is_unchanged_by_an_internal_account_transfer() -> None:
    header = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,WeightedExternalFlowGBP,"
        "DailyReturn,TWRWealth,Drawdown\n"
    )
    invest = header + "2026-01-02,1000,1000,1000,,1,0\n" + "2026-01-05,500,-500,-250,0,1,0\n"
    isa = header + "2026-01-02,1000,1000,1000,,1,0\n" + "2026-01-05,1500,500,250,0,1,0\n"

    series = nav_series(invest, isa)

    assert series[-1]["invest"] == 500
    assert series[-1]["isa"] == 1500
    assert series[-1]["total"] == 2000
    assert series[-1]["investTwr"] == 0
    assert series[-1]["isaTwr"] == 0
    assert series[-1]["totalTwr"] == 0
    assert series[-1]["totalDrawdown"] == 0
    assert series[-1]["totalNetContributionsGbp"] == 2000
    assert series[-1]["totalNetPnlGbp"] == 0
    assert series[-1]["totalPnlDrawdownGbp"] == 0


def test_cash_deposit_changes_nav_but_not_net_pnl_or_combined_twr() -> None:
    header = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,WeightedExternalFlowGBP,"
        "DailyReturn,TWRWealth,Drawdown\n"
    )
    invest = (
        header
        + "2026-01-02,1000,1000,1000,,1,0\n"
        + "2026-01-05,1100,0,0,0.1,1.1,0\n"
        + "2026-01-06,1600,500,500,0,1.1,0\n"
    )

    series = nav_series(invest, header)

    assert series[-1]["invest"] == 1600
    assert series[-1]["investNetContributionsGbp"] == 1500
    assert series[-1]["investNetPnlGbp"] == 100
    assert series[-1]["investPnlDrawdownGbp"] == 0
    assert series[-1]["totalNetPnlGbp"] == 100
    assert series[-1]["totalTwr"] == pytest.approx(0.1)


def test_money_drawdown_is_measured_from_peak_net_pnl_in_gbp() -> None:
    header = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,WeightedExternalFlowGBP,"
        "DailyReturn,TWRWealth,Drawdown\n"
    )
    invest = (
        header
        + "2026-01-02,1000,1000,1000,,1,0\n"
        + "2026-01-05,1100,0,0,0.1,1.1,0\n"
        + "2026-01-06,1050,0,0,-0.0454545,1.05,-0.0454545\n"
    )

    series = nav_series(invest, header)

    assert series[-1]["totalNetPnlGbp"] == 50
    assert series[-1]["totalPnlDrawdownGbp"] == -50


def test_new_account_funding_is_neutral_at_the_combined_portfolio_boundary() -> None:
    header = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,WeightedExternalFlowGBP,"
        "DailyReturn,TWRWealth,Drawdown\n"
    )
    invest = header + "2026-01-02,1000,1000,1000,,1,0\n" + "2026-01-05,1100,0,0,0.1,1.1,0\n"
    isa = header + "2026-01-05,1000,1000,0,,1,0\n"

    series = nav_series(invest, isa)

    assert series[-1]["total"] == 2100
    assert series[-1]["totalNetContributionsGbp"] == 2000
    assert series[-1]["totalNetPnlGbp"] == 100
    assert series[-1]["totalTwr"] == pytest.approx(0.1)


def test_imported_cfd_is_exposed_in_all_account_nav_but_not_holdings(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    yahoo = report / "yahoo_nav"
    synthetic_path = yahoo / "synthetic_nav_metrics.json"
    synthetic = json.loads(synthetic_path.read_text(encoding="utf-8"))
    synthetic["C"] = {
        "account": "C",
        "end": "2026-08-01",
        "ending_nav_gbp": 70.0,
        "net_external_flows_gbp": 100.0,
        "realized_profit_loss_gbp": -30.0,
        "reconciliation_gap_gbp": 70.0,
        "reconciliation_status": "warning",
        "closed_positions": 1,
        "overnight_charges_gbp": -5.0,
        "pnl_sharpe_proxy": -1.2,
        "max_drawdown_gbp": -30.0,
        "nav_quality": "realized_cash_equity_proxy",
        "true_nav_available": False,
        "source": "fixture.csv",
        "warning": "proxy",
    }
    synthetic_path.write_text(
        json.dumps(synthetic),
        encoding="utf-8",
    )
    (yahoo / "daily_nav_c.csv").write_text(
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,RealizedPnLGBP,DailyReturn,TWRWealth,"
        "Drawdown,CFDProxyDrawdownGBP\n"
        "2026-07-31,70,0,70,100,100,-30,,,,-30\n"
        "2026-08-01,70,0,70,0,0,0,,,,\n",
        encoding="utf-8",
    )
    store = ArtifactStore(tmp_path / "runtime")
    manifest = typed_fixture(research_root, store)
    payload = build_dashboard_data(store, manifest)

    assert payload["totalValueGbp"] == 2000
    assert payload["householdTotalValueGbp"] == 2070
    assert payload["cfd"]["endingValueGbp"] == 70
    assert payload["cfd"]["staleAfterDays"] == 14
    assert payload["cfd"]["isStale"] is False
    assert payload["accounts"][-1]["code"] == "C"
    assert payload["accounts"][-1]["name"] == "CFD"
    assert payload["accounts"][-1]["accountType"] == "cfd-imported"
    assert payload["accounts"][-1]["isInvestable"] is False
    assert all(row["account"] in {"A", "B"} for row in payload["holdings"])
    assert payload["nav"][-1]["cfd"] == 70
    assert payload["nav"][-1]["household"] == 2110


def test_cfd_and_household_money_lenses_keep_internal_transfers_out_of_household_flow() -> None:
    account_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown\n"
    )
    invest = (
        account_header
        + "2026-01-01,0,100,100,100,100,,,\n"
        + "2026-01-02,0,110,110,0,0,0.1,1.1,0\n"
    )
    isa = account_header + "2026-01-01,0,100,100,100,100,,,\n" + "2026-01-02,0,100,100,0,0,0,1,0\n"
    cfd = (
        "Date,SyntheticNAVGBP,RealisedCashEquityProxyGBP,"
        "CumulativeAccountCashFlowGBP,CumulativeHouseholdExternalFlowGBP,"
        "CumulativeRealisedPnLGBP,RealisedPnLDrawdownGBP,"
        "CumulativeClosedAfterFXGBP,CumulativeOvernightInterestGBP,"
        "CumulativeDividendAdjustmentGBP\n"
        "2026-01-01,50,50,70,50,-20,-20,-10,-12,2\n"
        "2026-01-02,55,55,70,50,-15,-15,-5,-12,2\n"
    )

    series = nav_series(invest, isa, cfd)
    latest = series[-1]

    assert latest["cfd"] == 55
    assert latest["cfdNetContributionsGbp"] == 70
    assert latest["cfdNetPnlGbp"] == -15
    assert latest["cfdPnlDrawdownGbp"] == -15
    assert latest["cfdOvernightInterestGbp"] == -12
    assert latest["household"] == 265
    assert latest["householdNetContributionsGbp"] == 250
    assert latest["householdNetPnlGbp"] == 15


def test_household_money_lens_cancels_a_verified_invest_to_cfd_transfer() -> None:
    header = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,WeightedExternalFlowGBP,"
        "DailyReturn,TWRWealth,Drawdown\n"
    )
    invest = header + "2026-01-01,100,100,100,,1,0\n" + "2026-01-02,80,-20,-20,0,1,0\n"
    isa = header + "2026-01-01,100,100,100,,1,0\n" + "2026-01-02,100,0,0,0,1,0\n"
    cfd = (
        "Date,RealisedCashEquityProxyGBP,CumulativeAccountCashFlowGBP,"
        "CumulativeHouseholdExternalFlowGBP,"
        "CumulativeInternalTransferCounterflowGBP,"
        "CumulativeMatchedInternalTransferCounterflowGBP,"
        "CumulativeUnmatchedInternalTransferGBP,HouseholdTransferMatchStatus,"
        "CumulativeRealisedPnLGBP,RealisedPnLDrawdownGBP\n"
        "2026-01-01,50,50,50,0,0,0,verified,0,0\n"
        "2026-01-02,70,70,50,20,20,0,verified,0,0\n"
    )

    latest = nav_series(invest, isa, cfd)[-1]

    assert latest["household"] == 250
    assert latest["householdInternalTransferCounterflowGbp"] == 20
    assert latest["householdUnmatchedInternalTransferGbp"] == 0
    assert latest["householdTransferMatchStatus"] == "verified"
    assert latest["householdNetContributionsGbp"] == 250
    assert latest["householdNetPnlGbp"] == 0


def test_household_money_lens_uses_labelled_counterflow_when_verification_is_partial() -> None:
    header = (
        "Date,SyntheticNAVGBP,ExternalFlowGBP,WeightedExternalFlowGBP,"
        "DailyReturn,TWRWealth,Drawdown\n"
    )
    invest = header + "2026-01-01,100,100,100,,1,0\n" + "2026-01-02,50,-50,-50,0,1,0\n"
    isa = header + "2026-01-01,100,100,100,,1,0\n" + "2026-01-02,100,0,0,0,1,0\n"
    cfd = (
        "Date,RealisedCashEquityProxyGBP,CumulativeAccountCashFlowGBP,"
        "CumulativeHouseholdExternalFlowGBP,"
        "CumulativeInternalTransferCounterflowGBP,"
        "CumulativeMatchedInternalTransferCounterflowGBP,"
        "CumulativeUnmatchedInternalTransferGBP,HouseholdTransferMatchStatus,"
        "CumulativeRealisedPnLGBP,RealisedPnLDrawdownGBP\n"
        "2026-01-01,100,100,100,0,0,0,verified,0,0\n"
        "2026-01-02,160,160,100,60,0,60,partial,0,0\n"
    )

    latest = nav_series(invest, isa, cfd)[-1]

    assert latest["household"] == 310
    assert latest["householdInternalTransferCounterflowGbp"] == 60
    assert latest["householdUnmatchedInternalTransferGbp"] == 60
    assert latest["householdTransferMatchStatus"] == "partial"
    assert latest["householdNetContributionsGbp"] == 310
    assert latest["householdNetPnlGbp"] == 0


def test_technical_contract_preserves_adr_coverage_and_parity() -> None:
    rows = technical_rows(
        {
            "as_of": "2026-08-04",
            "rows": [
                {
                    "ticker": "SKHY",
                    "currency": "USD",
                    "price": 154.38,
                    "history_coverage": {
                        "requested_period": "3y",
                        "available_sessions": 18,
                        "first_session": "2026-07-10",
                        "last_session": "2026-08-04",
                        "complete": False,
                        "warning": "No synthetic backfill was used.",
                    },
                    "adr_research": {
                        "security_type": "ADR",
                        "adr_ticker": "SKHY",
                        "primary_ticker": "000660.KS",
                        "depositary": "Citibank",
                        "ordinary_shares_per_adr": 0.1,
                        "adr_per_ordinary_share": 10,
                        "adr_spot_usd": 154.38,
                        "primary_spot": 1_567_000,
                        "primary_currency": "KRW",
                        "fx_local_per_usd": 1429.6,
                        "parity_usd": 109.61,
                        "premium_to_parity": 0.4084,
                        "available_sessions": 18,
                        "first_trade_session": "2026-07-10",
                        "average_volume_20d": 1_000_000,
                        "average_dollar_volume_20d": 154_000_000,
                        "arbitrage_assumption": "none",
                        "warning": "Do not assume convergence.",
                        "ratio_source": "https://example.com",
                    },
                }
            ],
        }
    )

    assert rows[0]["currency"] == "USD"
    assert rows[0]["historyCoverage"]["availableSessions"] == 18
    assert rows[0]["historyCoverage"]["complete"] is False
    assert rows[0]["adrResearch"]["primaryTicker"] == "000660.KS"
    assert rows[0]["adrResearch"]["premiumToParity"] == pytest.approx(0.4084)


def test_typed_research_adapters_preserve_options_and_valuation_fields() -> None:
    options = option_rows(
        {
            "rows": [
                {
                    "ticker": "BE",
                    "spot": 25.0,
                    "captured_at": "2026-08-07T20:00:00+00:00",
                    "expiry_count": 2,
                    "aggregate": {
                        "put_call_oi_ratio": 0.8,
                        "call_oi_wall": {"strike": 30},
                        "put_oi_wall": {"strike": 20},
                        "max_pain_proxy": 25,
                        "net_gex_1pct_proxy": 1000,
                    },
                    "gamma_proxy": {"gamma_regime": "positive"},
                    "expiries": [
                        {
                            "expiry": "2026-09-18",
                            "days_to_expiry": 42,
                            "call_open_interest": 1200,
                            "put_open_interest": 960,
                            "put_call_oi_ratio": 0.8,
                            "call_oi_wall": {"strike": 30},
                            "put_oi_wall": {"strike": 20},
                            "max_pain_proxy": 25,
                        }
                    ],
                    "contracts": [
                        {
                            "expiry": "2026-09-18",
                            "side": "call",
                            "contract_symbol": "BE260918C00025000",
                            "strike": 25,
                            "last_price": 2.1,
                            "bid": 2.0,
                            "ask": 2.2,
                            "open_interest": 500,
                            "volume": 80,
                            "iv": 0.55,
                            "in_the_money": False,
                        }
                    ],
                }
            ]
        }
    )
    valuations = valuation_rows(
        {
            "as_of": "2026-08-07",
            "rows": [
                {
                    "ticker": "BE",
                    "price": 25.0,
                    "currency": "USD",
                    "lenses": {"forwardPE": 18.5, "priceToBook": 2.2},
                    "verdict": "lower-multiple",
                }
            ],
        }
    )

    assert options[0]["capturedAt"].startswith("2026-08-07")
    assert options[0]["callWall"] == 30
    assert options[0]["gammaRegime"] == "positive"
    assert options[0]["expiries"][0]["daysToExpiry"] == 42
    assert options[0]["contracts"][0]["bid"] == 2.0
    assert valuations[0]["ticker"] == "BE"
    assert valuations[0]["spot"] == 25.0
    assert valuations[0]["forwardPe"] == 18.5
    assert valuations[0]["priceToBook"] == 2.2


def test_technical_readings_expose_real_observations_and_preserve_missing():
    source = {
        "rows": [
            {
                "ticker": "TEST",
                "momentum": {"stochastic_k14": 42},
                "trend_strength": {"atr14": 1.5, "adx14": 20, "plus_di14": 0},
                "volume": {"volume": 0, "average_volume_20d": 1000, "volume_vs_20d": 0},
                "structure": {"high52": 123, "bollinger": {"pct_b": 0.8, "bandwidth": 0.2}},
            }
        ]
    }
    row = technical_rows(source)[0]
    assert row["atr"] == 1.5
    assert row["adx"] == 20
    assert row["plusDi"] == 0
    assert row["minusDi"] is None
    assert row["stochasticK"] == 42
    assert row["stochasticD"] is None
    assert row["volume"] == 0
    assert row["relativeVolume20d"] == 0
    assert row["averageVolume20d"] == 1000
    assert row["bollingerPosition"] == 0.8
    assert row["bollingerWidth"] == 0.2
    assert row["low52w"] is None


@pytest.mark.parametrize(
    ("opening", "observed", "closed_markets"),
    [
        ("2026-11-28T13:00:00Z", "2026-11-28T17:30:00Z", {"US", "LSE"}),
        ("2026-11-28T00:15:00Z", "2026-11-28T01:00:00Z", {"LSE"}),
        ("2026-11-27T16:00:00Z", "2026-11-28T17:30:00Z", set()),
        ("2026-11-26T00:15:00Z", "2026-11-26T17:30:00Z", {"US"}),
        ("2026-08-31T00:15:00Z", "2026-08-31T17:30:00Z", {"LSE"}),
        ("2026-11-25T10:00:00Z", "2026-11-25T10:00:00Z", set()),
    ],
)
def test_holdings_mark_a_sessionless_listing_window_only(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    opening: str,
    observed: str,
    closed_markets: set[str],
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    path = report / "broker_snapshot_metrics.json"
    snapshot = json.loads(path.read_text())
    row = {
        "quantity": "2",
        "current_value_gbp": "40",
        "total_cost_gbp": "30",
        "unrealized_profit_loss_gbp": "10",
    }
    positions = [
        {**row, "name": "US stock", "ticker": "SYN", "broker_ticker": "SYN_US_EQ"},
        {**row, "name": "UK stock", "ticker": "SYN", "broker_ticker": "SYNl_EQ"},
        {**row, "name": "Unknown stock", "ticker": "UNK", "price_currency": "USD"},
        {**row, "name": "New US stock", "ticker": "NEW", "broker_ticker": "NEW_US_EQ"},
        {**row, "name": "FX move", "ticker": "FX", "broker_ticker": "FX_US_EQ"},
    ]
    snapshot["accounts"]["A"].update(fetched_at=observed, positions=positions)
    path.write_text(json.dumps(snapshot))
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    baseline, _ = update_day_attribution(
        None,
        {
            "A": {
                "fetched_at": opening,
                "positions": [
                    {**position, "current_value_gbp": "39"}
                    if position["ticker"] == "FX"
                    else position
                    for position in positions
                    if position["ticker"] != "NEW"
                ],
            }
        },
    )
    _, attribution = update_day_attribution(
        baseline.model_dump(mode="json"), {"A": snapshot["accounts"]["A"]}
    )
    _publish_day_attribution(store, attribution.model_dump(mode="json", by_alias=False))

    payload = DashboardResponse.model_validate(build_dashboard_data(store))
    holdings = {holding.name: holding for holding in payload.holdings if holding.account == "A"}
    for market, name in (("US", "US stock"), ("LSE", "UK stock")):
        assert holdings[name].day_change_closed_on == (
            observed[:10] if market in closed_markets else None
        )
        assert holdings[name].day_change_date == attribution.day.isoformat()
        assert holdings[name].day_change_gbp == holdings[name].day_change_pct == 0
    assert holdings["New US stock"].day_change_closed_on == (
        observed[:10] if "US" in closed_markets else None
    )
    assert holdings["New US stock"].day_change_gbp is None
    assert holdings["New US stock"].day_change_date is None
    assert holdings["Unknown stock"].day_change_closed_on is None
    assert holdings["Unknown stock"].day_change_gbp == 0
    assert holdings["FX move"].day_change_closed_on is None
    assert holdings["FX move"].day_change_gbp == 1


def test_missing_fx_in_one_account_withholds_partial_portfolio_valuation():
    header = "Date,SyntheticNAVGBP,PerformanceStatus\n"
    invest = header + "2026-01-02,,unavailable_fx\n"
    isa = header + "2026-01-02,100,eligible\n"
    point = nav_series(invest, isa)[0]
    assert point["isa"] == 100
    assert point["invest"] is point["total"] is point["household"] is None
    assert point["flowStatus"] == "unverified"
