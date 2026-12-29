from functools import partial

import pandas as pd
import pytest
from trading_max.application.nav_stages import AccountNavStage
from trading_max.application.stages import StageContext
from trading_max_api.agent.deps import AssistantDepsFactory
from trading_max_api.agent.insights import FXArgs, fx_data
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.dashboard_models import NavPoint
from trading_max_api.history_reader import load_history
from trading_max_api.projections.range_attribution import range_attribution

SECURITIES = "account/nav/securities_a.json"
WINDOW = "account/attribution/window.json"


@pytest.fixture
def portfolio(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path)
    artifacts = store.immutable_artifacts
    snapshots = store.immutable_snapshots
    export = tmp_path / "ledger.csv"
    export.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Currency (Price / share),Exchange rate,Total,Currency (Total),Currency conversion fee,Result\n"
        "Deposit,2025-12-30T08:00:00Z,,,,deposit,,,,,500,GBP,0,0\n"
        "Market buy,2025-12-31T12:00:00Z,GB0000000001,AAA,AAA plc,buy,1,500,GBP,1,500,GBP,0,0\n"
    )

    def prices(symbol, start, end):
        return pd.DataFrame({"Close": 500.0}, index=pd.bdate_range(start, end))

    stage = AccountNavStage(artifacts, snapshots, history_loader=prices)
    monkeypatch.setattr(stage, "_historical_export", lambda _: export)
    refs = {}

    def publish(day, value, cash=0, hour=16, *, include_securities=True):
        at = f"{day}T{hour}:00:00Z"
        account = {
            "fetched_at": at,
            "total_value_gbp": value + cash,
            "cash_gbp": cash,
            "investments_value_gbp": value,
            "positions": [
                {
                    "ticker": "AAA",
                    "isin": "GB0000000001",
                    "price_currency": "GBP",
                    "quantity": 1,
                    "current_value_gbp": value,
                }
            ],
        }
        inputs = {
            "account/selection.json": {"profiles": ["invest"]},
            "account/invest.json": account,
            "account/broker_snapshot_metrics.json": {"accounts": {"A": account}},
            WINDOW: {
                "day": day,
                "start_day": day,
                "accounts": {"A": {"since": day + "T08:00:00Z", "as_of": at}},
            },
        }
        incoming = [artifacts.put_json(key=k, payload=v).ref for k, v in inputs.items()]
        result = stage.run(
            StageContext(
                job_id="nav",
                scope="accounts",
                upstream_artifact_ids=tuple(ref.artifact_id for ref in incoming),
            )
        )
        for ref in [*incoming, *result.artifacts]:
            if include_securities or ref.key != SECURITIES:
                refs[ref.key] = ref
        snapshots.publish(scope="accounts", source="fixture", artifacts=refs.values())

    return store, publish, export


def test_nav_marks_advance_ytd_and_all_without_trades(portfolio):
    store, publish, _ = portfolio
    publish("2025-12-31", 500)
    publish("2026-01-01", 500)
    publish("2026-01-02", 550)
    publish("2026-01-05", 600)
    manifest = store.latest_manifest()
    read = partial(store.read_json, manifest.run_id)
    history = load_history(store, manifest, scope="invest")
    for period in ("YTD", "ALL"):
        result = range_attribution(read(WINDOW), period, "invest", {"A"}, read, history)
        rows = result["accounts"]["A"]["contributions"]
        assert [(row["ticker"], float(row["contribution_gbp"])) for row in rows] == [("AAA", 100)]
        fx = fx_data(AssistantDepsFactory(store).for_run(), FXArgs(scope="invest", period=period))
        assert fx["data"]["accounts"]["invest"]["contribution_gbp"] == 100
    ledger = read(SECURITIES)
    assert ledger["days"] == [point.date for point in history[0]]
    assert ledger["as_of"] == read("account/nav/cash_flows_a.json")["covered_until"]
    assert ledger["securities"][0]["pnl_gbp"] == [0, 0, 50, 100]


def test_missing_replay_stays_unavailable_on_append(portfolio):
    store, publish, _ = portfolio
    publish("2025-12-31", 500, include_securities=False)
    publish("2026-01-01", 510)
    fx = fx_data(AssistantDepsFactory(store).for_run(), FXArgs(scope="invest", period="YTD"))
    assert fx["quality"]["reason_code"] == "position_attribution_unavailable"


def test_existing_gap_is_replayed_before_advancing_security_marks(portfolio):
    store, publish, _ = portfolio
    publish("2025-12-31", 500)
    publish("2026-01-01", 500, include_securities=False)
    publish("2026-01-02", 550)
    ledger = store.read_json(store.latest_manifest().run_id, SECURITIES)
    assert ledger["days"][-3:] == ["2025-12-31", "2026-01-01", "2026-01-02"]
    assert ledger["securities"][0]["pnl_gbp"] == [0, 0, 50]


def test_same_day_replacement_after_deposit_counts_only_the_price_move(portfolio):
    store, publish, export = portfolio
    publish("2025-12-31", 500)
    publish("2026-01-01", 500)
    with export.open("a") as ledger:
        ledger.write("Deposit,2026-01-02T09:00:00Z,,,,second,,,,,200,GBP,0,0\n")
        ledger.write("Interest on cash,2026-01-02T10:00:00Z,,,,interest,,,,,2,GBP,0,0\n")
    publish("2026-01-02", 550, cash=202)
    publish("2026-01-02", 580, cash=202, hour=17)
    publish("2026-01-05", 590, cash=202)
    manifest = store.latest_manifest()
    ledger = store.read_json(manifest.run_id, SECURITIES)
    assert ledger["days"].count("2026-01-02") == 1
    assert ledger["securities"][0]["pnl_gbp"] == [0, 0, 80, 90]
    assert ledger["cash_income_gbp"] == [0, 0, 0, 2, 2]
    daily, _ = load_history(store, manifest, scope="invest")
    assert daily[-1].invest == 792
    assert daily[-1].invest_net_pnl_gbp == 92
    fx = fx_data(AssistantDepsFactory(store).for_run(), FXArgs(scope="invest", period="YTD"))
    account = fx["data"]["accounts"]["invest"]
    assert (account["contribution_gbp"], account["cash_income_gbp"]) == (90, 2)


def test_intraday_chart_and_previous_close_explain_different_changes(portfolio):
    store, publish, _ = portfolio
    publish("2025-12-31", 100)
    publish("2026-01-01", 102)
    read = partial(store.read_json, store.latest_manifest().run_id)
    intraday = [
        NavPoint.model_construct(date=f"2026-01-01T{hour}:00:00Z", invest=value)
        for hour, value in [(10, 101), (16, 102)]
    ]
    result = range_attribution(read(WINDOW), "1M", "invest", {"A"}, read, ([], intraday))
    account = result["accounts"]["A"]
    assert account["since"] == intraday[0].date
    chart = intraday[-1].invest - intraday[0].invest
    attributed = float(account["contributions"][0]["contribution_gbp"])
    assert (chart, attributed, chart - attributed) == (1, 2, -1)
