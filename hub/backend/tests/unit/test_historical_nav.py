from __future__ import annotations

import csv
import io
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from trading_max.analytics.historical_nav import (
    BrokerSnapshotEvidence,
    HistoricalListingCache,
    HistoricalNavError,
    LedgerEvent,
    _candidate_symbols,
    _resolve_price_series,
    _trade_columns,
    date_withdrawals_by_broker_cash,
    ledger_events,
    reconstruct_historical_nav,
)
from trading_max.analytics.ledger import load_transactions


def _export(path: Path) -> Path:
    pd.DataFrame(
        [
            {
                "Action": "Deposit",
                "Time (UTC)": "2026-01-02T08:00:00Z",
                "ISIN": "",
                "Ticker": "",
                "Name": "",
                "ID": "deposit-1",
                "No. of shares": None,
                "Price / share": None,
                "Currency (Price / share)": "",
                "Exchange rate": None,
                "Total": 100.0,
                "Currency conversion fee": 0.0,
                "Result": 0.0,
            },
            {
                "Action": "Market buy",
                "Time (UTC)": "2026-01-05T15:00:00Z",
                "ISIN": "US0000000001",
                "Ticker": "AAA",
                "Name": "AAA Corp",
                "ID": "buy-1",
                "No. of shares": 10.0,
                "Price / share": 10.0,
                "Currency (Price / share)": "USD",
                "Exchange rate": 2.0,
                "Total": 50.0,
                "Currency conversion fee": 0.0,
                "Result": 0.0,
            },
        ]
    ).to_csv(path, index=False)
    return path


def _history(symbol: str, _start, _end) -> pd.DataFrame:
    if symbol == "GBPUSD=X":
        return pd.DataFrame(
            {"Close": [2.0, 2.0, 2.0], "Stock Splits": [0.0, 0.0, 0.0]},
            index=pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06"]),
        )
    if symbol == "AAA":
        return pd.DataFrame(
            {"Close": [10.0, 12.0], "Stock Splits": [0.0, 0.0]},
            index=pd.to_datetime(["2026-01-05", "2026-01-06"]),
        )
    return pd.DataFrame()


def _account(*, quantity: float = 10.0) -> dict:
    return {
        "fetched_at": "2026-01-06T20:00:00Z",
        "total_value_gbp": 110.0,
        "cash_gbp": 50.0,
        "investments_value_gbp": 60.0,
        "positions": [
            {
                "ticker": "AAA",
                "isin": "US0000000001",
                "quantity": quantity,
                "price_currency": "USD",
            }
        ],
    }


@pytest.fixture
def first_day_holding(tmp_path):
    path = _export(tmp_path / "transfer.csv")
    buy = pd.read_csv(path).iloc[1:].copy()
    buy["Total"] = 0
    buy.to_csv(path, index=False)
    account = {
        **_account(),
        "fetched_at": "2026-01-05T20:00:00Z",
        "cash_gbp": 0,
        "investments_value_gbp": 50,
        "total_value_gbp": 50,
    }
    return path, account


def test_first_day_holding_without_cash_movement(first_day_holding):
    path, account = first_day_holding
    result = reconstruct_historical_nav(export_path=path, account=account, history_loader=_history)
    [row] = csv.DictReader(io.StringIO(result.content.decode()))
    assert row["Date"] == "2026-01-05"
    assert row["ValuationSource"] == "broker_native"
    assert row["CashGBP"] == row["ExternalFlowGBP"] == "0.00000000"
    assert row["MarketValueGBP"] == row["SyntheticNAVGBP"] == "50.00000000"
    assert row["DailyReturn"] == row["TWRWealth"] == ""
    assert result.cash_flows.events == []
    assert result.terminal_value_gap_gbp == 0

    next_day = reconstruct_historical_nav(
        export_path=path,
        account={**_account(), "cash_gbp": 0, "total_value_gbp": 60},
        history_loader=_history,
        previous_nav=result.content,
    )
    first, second = csv.DictReader(io.StringIO(next_day.content.decode()))
    assert first == row
    assert second["SyntheticNAVGBP"] == "60.00000000"
    assert second["DailyReturn"] == "0.200000000000"


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("AAA", "AAA: no usable market history"),
        ("GBPUSD=X", "GBPUSD history is unavailable"),
        ("stale_fx", "USD FX stale"),
        ("prior_close_only", "AAA: no usable market history"),
    ],
)
def test_first_day_holding_requires_price_and_fx(first_day_holding, missing, reason):
    path, account = first_day_holding

    def history(symbol, start, end):
        if symbol == missing:
            return pd.DataFrame()
        if symbol == "GBPUSD=X" and missing == "stale_fx":
            return pd.DataFrame({"Close": [2]}, index=pd.to_datetime(["2025-12-26"]))
        if symbol == "AAA" and missing == "prior_close_only":
            return pd.DataFrame({"Close": [10]}, index=pd.to_datetime(["2026-01-02"]))
        return _history(symbol, start, end)

    with pytest.raises(HistoricalNavError, match=reason):
        reconstruct_historical_nav(export_path=path, account=account, history_loader=history)


def test_cash_flow_timeline_preserves_timing_and_reconciles_daily_amounts(tmp_path):
    path = _export(tmp_path / "ledger.csv")
    rows = pd.read_csv(path).fillna("").to_dict("records")
    for stamp, amount in [("2026-01-06T12:00:00Z", -10), ("2026-01-06T15:00:00Z", 20)]:
        rows.append(
            {
                **rows[0],
                "ID": stamp,
                "Action": "Deposit" if amount > 0 else "Withdrawal",
                "Time (UTC)": stamp,
                "Total": amount,
            }
        )
    pd.DataFrame(rows).to_csv(path, index=False)
    account = {**_account(), "cash_gbp": 60, "total_value_gbp": 120}
    result = reconstruct_historical_nav(export_path=path, account=account, history_loader=_history)
    assert result.cash_flows.verified
    assert [event.occurred_at.hour for event in result.cash_flows.events] == [8, 12, 15]
    assert [event.amount_gbp for event in result.cash_flows.events] == [100, -10, 20]
    daily = list(csv.DictReader(io.StringIO(result.content.decode())))
    assert sum(float(row["ExternalFlowGBP"]) for row in daily) == sum(
        event.amount_gbp for event in result.cash_flows.events
    )


def test_nav_refresh_reuses_reconciled_cash_flows_but_rechecks_changed_cash(tmp_path, monkeypatch):
    from trading_max.application.nav_stages import AccountNavStage
    from trading_max.application.stages import StageContext
    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

    export = _export(tmp_path / "ledger.csv")
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path)
    calls = []

    def prices(symbol, start, end):
        calls.append(symbol)
        return _history(symbol, start, end)

    stage = AccountNavStage(artifacts, snapshots, history_loader=prices)
    monkeypatch.setattr(stage, "_historical_export", lambda _profile: export)

    def refresh(account):
        inputs = [
            artifacts.put_json(
                key=f"account/{profile}.json",
                payload=account,
                kind="account",
                producer_version="fixture",
            ).ref
            for profile in ("invest", "isa")
        ]
        result = stage.run(
            StageContext(
                job_id="refresh",
                scope="accounts",
                upstream_artifact_ids=tuple(ref.artifact_id for ref in inputs),
            )
        )
        snapshots.publish(scope="accounts", source="fixture", artifacts=list(result.artifacts))
        return [
            artifacts.get_json(ref.artifact_id).payload
            for ref in result.artifacts
            if ref.kind == "account_cash_flows"
        ]

    initial = refresh(_account())
    assert calls and all(flow["verified"] for flow in initial)
    calls.clear()
    marked = {
        **_account(),
        "fetched_at": "2026-01-07T20:00:00Z",
        "total_value_gbp": 120,
        "investments_value_gbp": 70,
    }
    advanced = refresh(marked)
    assert not calls
    assert all(flow["covered_until"] == marked["fetched_at"] for flow in advanced)
    assert [flow["events"] for flow in advanced] == [flow["events"] for flow in initial]

    checked = refresh({**marked, "cash_gbp": 75, "total_value_gbp": 145})
    assert calls
    assert all(not flow["verified"] for flow in checked)


def test_confirmed_listing_survives_next_rebuild_and_is_rediscovered_after_expiry(tmp_path):
    export = _export(tmp_path / "ledger.csv")
    calls = []
    now = 100.0

    def prices(symbol, start, end):
        calls.append(symbol)
        return _history(symbol, start, end)

    def rebuild():
        return reconstruct_historical_nav(
            export_path=export,
            account=_account(),
            history_loader=prices,
            listing_cache=HistoricalListingCache(tmp_path / "listings", clock=lambda: now),
        )

    original = rebuild()
    assert original.symbols == {"isin:US0000000001": "AAA"}
    assert calls == ["GBPUSD=X", "AAA", "AAA.L"]

    calls.clear()
    assert rebuild().content == original.content
    assert calls == ["GBPUSD=X", "AAA"]

    now += HistoricalListingCache.max_age_seconds
    calls.clear()
    assert rebuild().content == original.content
    assert calls == ["GBPUSD=X", "AAA", "AAA.L"]


@pytest.mark.parametrize("failure", ["empty", "mismatch"])
def test_unusable_cached_listing_rediscovers_london_usd_listing(tmp_path, failure):
    export = _export(tmp_path / "ledger.csv")
    cache = HistoricalListingCache(tmp_path / "listings")
    calls = []
    use_london = False

    def prices(symbol, start, end):
        calls.append(symbol)
        if not use_london:
            return _history(symbol, start, end)
        if symbol == "AAA":
            return pd.DataFrame() if failure == "empty" else _history("AAA", start, end) * 10
        return _history("AAA" if symbol == "AAA.L" else symbol, start, end)

    def rebuild():
        return reconstruct_historical_nav(
            export_path=export,
            account=_account(),
            history_loader=prices,
            listing_cache=cache,
        )

    original = rebuild()
    use_london = True
    calls.clear()
    london = rebuild()
    assert london.symbols == {"isin:US0000000001": "AAA.L"}
    assert london.content == original.content
    assert calls == ["GBPUSD=X", "AAA", "AAA.L"]

    calls.clear()
    assert rebuild().symbols == london.symbols
    assert calls == ["GBPUSD=X", "AAA.L"]


def test_usd_quote_currency_still_discovers_london_listing() -> None:
    assert _candidate_symbols("GOO3", "USD") == ("GOO3", "GOO3.L")


@pytest.mark.parametrize(
    "ticker,currency", [("EIMI.L", "USD"), ("IGLT.L", "GBX"), ("AAA.DE", "EUR")]
)
def test_explicit_provider_venue_does_not_receive_another_suffix(
    ticker: str, currency: str
) -> None:
    assert _candidate_symbols(ticker, currency) == (ticker,)


def test_refresh_after_offline_gap_backfills_prices_and_preserves_broker_marks(
    tmp_path, monkeypatch
):
    from trading_max.application.nav_stages import AccountNavStage
    from trading_max.application.stages import StageContext
    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

    export = _export(tmp_path / "ledger.csv")
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path)
    calls = []

    def prices(symbol, start, end):
        calls.append(symbol)
        frame = _history(symbol, start, end)
        if symbol in {"AAA", "GBPUSD=X"}:
            later = pd.DataFrame(
                {"Close": [14, 16, 18] if symbol == "AAA" else [2, 2, 2], "Stock Splits": 0.0},
                index=pd.to_datetime(["2026-01-07", "2026-01-08", "2026-01-09"]),
            )
            frame = pd.concat([frame, later])
            return frame.loc[: end.isoformat()]
        return frame

    stage = AccountNavStage(artifacts, snapshots, history_loader=prices)
    monkeypatch.setattr(stage, "_historical_export", lambda _profile: export)

    def refresh(account):
        inputs = [
            artifacts.put_json(key=f"account/{profile}.json", payload=account)
            for profile in ("invest", "isa")
        ]
        result = stage.run(
            StageContext(
                job_id="refresh",
                scope="accounts",
                upstream_artifact_ids=tuple(item.ref.artifact_id for item in inputs),
            )
        )
        snapshots.publish(scope="accounts", source="fixture", artifacts=result.artifacts)
        ref = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_a.csv")
        return list(
            csv.DictReader(io.StringIO(artifacts.get_bytes(ref.artifact_id).path.read_text()))
        )

    first = refresh({**_account(), "total_value_gbp": 111, "investments_value_gbp": 61})
    assert first[-1]["ValuationSource"] == "broker_native"
    calls.clear()
    rows = refresh(
        {
            **_account(),
            "fetched_at": "2026-01-09T20:00:00Z",
            "total_value_gbp": 145,
            "investments_value_gbp": 95,
        }
    )
    by_date = {row["Date"]: row for row in rows}
    assert calls
    assert float(by_date["2026-01-07"]["SyntheticNAVGBP"]) == 120
    assert float(by_date["2026-01-08"]["SyntheticNAVGBP"]) == 130
    assert by_date["2026-01-07"]["ValuationSource"] == "synthetic_reconstruction"
    assert float(by_date["2026-01-06"]["SyntheticNAVGBP"]) == 111
    assert by_date["2026-01-06"]["ValuationSource"] == "broker_native"
    assert float(by_date["2026-01-09"]["SyntheticNAVGBP"]) == 145
    assert by_date["2026-01-09"]["ValuationSource"] == "broker_native"
    assert float(by_date["2026-01-09"]["TWRWealth"]) == pytest.approx(1.45)


def test_eur_quote_currency_discovers_provider_venue_candidates() -> None:
    assert _candidate_symbols("HY9H", "EUR") == (
        "HY9H",
        "HY9H.F",
        "HY9H.DE",
        "HY9H.AS",
        "HY9H.PA",
        "HY9H.MI",
        "HY9H.L",
    )


def test_reconstruction_preserves_weekend_broker_dates(tmp_path: Path) -> None:
    from trading_max.analytics.nav import append_valuation

    export = _export(tmp_path / "ledger.csv")
    first = reconstruct_historical_nav(
        export_path=export, account=_account(), history_loader=_history
    )
    weekend = append_valuation(
        first.content.decode(), date="2026-01-10", value=113, cash=50, invested=63
    )
    result = reconstruct_historical_nav(
        export_path=export,
        account={
            **_account(),
            "fetched_at": "2026-01-11T12:00:00Z",
            "total_value_gbp": 114,
            "investments_value_gbp": 64,
        },
        history_loader=_history,
        previous_nav=weekend,
    )
    rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(result.content.decode()))}
    assert rows["2026-01-10"]["ValuationSource"] == "broker_native"
    assert float(rows["2026-01-10"]["SyntheticNAVGBP"]) == 113
    assert rows["2026-01-11"]["ValuationSource"] == "broker_native"
    assert float(rows["2026-01-11"]["SyntheticNAVGBP"]) == 114
    assert rows["2026-01-09"]["ValuationSource"] == "synthetic_reconstruction"


def _replay_retained_row(
    tmp_path: Path,
    *,
    cash: float | str,
    invested: float | str = 63,
    value: float | str = 113,
    drop_residual_column: bool = False,
) -> dict[str, dict[str, str]]:
    from trading_max.analytics.nav import append_valuation

    export = _export(tmp_path / "ledger.csv")
    first = reconstruct_historical_nav(
        export_path=export, account=_account(), history_loader=_history
    )
    retained = append_valuation(
        first.content.decode(), date="2026-01-10", value=value, cash=cash, invested=invested
    )
    if drop_residual_column:
        raw_rows = list(csv.DictReader(io.StringIO(retained.decode())))
        fields = [name for name in raw_rows[0] if name != "BrokerResidualGBP"]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for row in raw_rows:
            row.pop("BrokerResidualGBP", None)
            writer.writerow(row)
        retained = buf.getvalue().encode()
    result = reconstruct_historical_nav(
        export_path=export,
        account={
            **_account(),
            "fetched_at": "2026-01-11T12:00:00Z",
            "total_value_gbp": 114,
            "investments_value_gbp": 64,
        },
        history_loader=_history,
        previous_nav=retained,
    )
    return {row["Date"]: row for row in csv.DictReader(io.StringIO(result.content.decode()))}


def test_replay_keeps_broker_total_when_a_retained_row_counted_pie_cash(tmp_path: Path) -> None:
    from trading_max.analytics.nav import append_valuation

    export = _export(tmp_path / "ledger.csv")
    first = reconstruct_historical_nav(
        export_path=export, account=_account(), history_loader=_history
    )
    retained = append_valuation(
        first.content.decode(),
        date="2026-01-10",
        value=113,
        cash=50.03,
        invested=63,
        observed_at="2026-01-10T20:00:00Z",
    )
    raw_rows = list(csv.DictReader(io.StringIO(retained.decode())))
    fields = [name for name in raw_rows[0] if name != "BrokerResidualGBP"]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for row in raw_rows:
        row.pop("BrokerResidualGBP", None)
        writer.writerow(row)
    legacy_pie_nav = buf.getvalue().encode()

    proven_snapshot = [
        {
            "fetched_at_utc": "2026-01-10T20:00:00Z",
            "account_summary": {
                "currency": "GBP",
                "totalValue": "113.00",
                "cash": {"availableToTrade": "50.00", "reservedForOrders": "0", "inPies": "0.03"},
                "investments": {"currentValue": "63.00"},
            },
        }
    ]
    rebuilt = reconstruct_historical_nav(
        export_path=export,
        account={
            **_account(),
            "fetched_at": "2026-01-11T12:00:00Z",
            "total_value_gbp": 114,
            "investments_value_gbp": 64,
        },
        history_loader=_history,
        previous_nav=legacy_pie_nav,
        broker_observations=proven_snapshot,
    )
    rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(rebuilt.content.decode()))}

    assert rows["2026-01-10"]["SyntheticNAVGBP"] == "113.00000000"
    assert rows["2026-01-10"]["MarketValueGBP"] == "63.00000000"
    assert rows["2026-01-10"]["CashGBP"] == "50.00000000"
    assert rows["2026-01-10"]["BrokerResidualGBP"] == "0.00000000"
    assert rows["2026-01-10"]["ValuationSource"] == "broker_native"


@pytest.mark.parametrize(
    ("value", "cash", "invested", "expected_residual"),
    [
        ("110.03", "50.00", "60.00", "0.03000000"),
        ("10.00", "1.05", "8.97", "-0.02000000"),
        ("113.00", "50.03", "63.00", "-0.03000000"),
    ],
)
def test_replay_preserves_legacy_v6_ordinary_and_unprovenanced_rows(
    tmp_path: Path,
    value: str,
    cash: str,
    invested: str,
    expected_residual: str,
) -> None:
    rows = _replay_retained_row(
        tmp_path,
        cash=cash,
        invested=invested,
        value=value,
        drop_residual_column=True,
    )

    row = rows["2026-01-10"]
    assert row["ValuationSource"] == "broker_native"
    assert row["CashGBP"] == f"{float(cash):.8f}"
    assert row["MarketValueGBP"] == f"{float(invested):.8f}"
    assert row["SyntheticNAVGBP"] == f"{float(value):.8f}"
    assert row["BrokerResidualGBP"] == expected_residual


def test_replay_still_rejects_a_retained_row_beyond_the_broker_tolerance(
    tmp_path: Path,
) -> None:
    with pytest.raises(HistoricalNavError, match="previous broker valuation does not reconcile"):
        _replay_retained_row(tmp_path, cash=55.0)


@pytest.mark.parametrize(
    ("value", "cash", "invested", "expected_residual"),
    [
        ("10.00", "1.05", "8.97", "-0.02000000"),
        ("10.00", "1.01", "8.97", "0.02000000"),
        ("100.00", "40.05", "60.00", "-0.05000000"),
        ("100.00", "39.95", "60.00", "0.05000000"),
        ("200.00", "10.10", "190.00", "-0.10000000"),
        ("110.03", "50.00", "60.00", "0.03000000"),
    ],
)
def test_replay_accepts_exact_decimal_tolerance_boundaries_and_keeps_residual(
    tmp_path: Path,
    value: str,
    cash: str,
    invested: str,
    expected_residual: str,
) -> None:
    rows = _replay_retained_row(tmp_path, cash=cash, invested=invested, value=value)

    row = rows["2026-01-10"]
    assert row["ValuationSource"] == "broker_native"
    assert row["SyntheticNAVGBP"] == f"{float(value):.8f}"
    assert row["CashGBP"] == f"{float(cash):.8f}"
    assert row["MarketValueGBP"] == f"{float(invested):.8f}"
    assert row["BrokerResidualGBP"] == expected_residual


@pytest.mark.parametrize(
    ("value", "cash", "invested"),
    [
        ("10.00", "1.0501", "8.97"),
        ("10.00", "1.0099", "8.97"),
        ("100.00", "40.0501", "60.00"),
        ("100.00", "39.9499", "60.00"),
        ("200.00", "10.1001", "190.00"),
    ],
)
def test_replay_rejects_retained_row_just_beyond_decimal_tolerance(
    tmp_path: Path,
    value: str,
    cash: str,
    invested: str,
) -> None:
    with pytest.raises(HistoricalNavError, match="previous broker valuation does not reconcile"):
        _replay_retained_row(tmp_path, cash=cash, invested=invested, value=value)


@pytest.mark.parametrize("event_time", ["2026-01-10T12:00:00Z", "2026-01-09T22:00:00Z"])
@pytest.mark.parametrize("amount", [100.0, -40.0])
def test_later_cash_flow_belongs_after_retained_broker_observation(
    tmp_path: Path, event_time: str, amount: float
) -> None:
    export = _export(tmp_path / "ledger.csv")

    def prices(symbol, _start, end):
        if symbol not in {"GBPUSD=X", "AAA"}:
            return pd.DataFrame()
        return pd.DataFrame(
            {"Close": 2.0 if symbol == "GBPUSD=X" else 10.0, "Stock Splits": 0.0},
            index=pd.bdate_range("2026-01-02", end),
        )

    account = {
        **_account(),
        "fetched_at": "2026-01-09T20:00:00Z",
        "investments_value_gbp": 50.0,
        "total_value_gbp": 100.0,
    }
    prior = reconstruct_historical_nav(export_path=export, account=account, history_loader=prices)
    ledger = pd.read_csv(export).fillna("").to_dict("records")
    ledger.append(
        {
            **ledger[0],
            "ID": "later-flow",
            "Action": "Deposit" if amount > 0 else "Withdrawal",
            "Time (UTC)": event_time,
            "Total": amount,
        }
    )
    pd.DataFrame(ledger).to_csv(export, index=False)
    current = {
        **account,
        "fetched_at": "2026-01-12T20:00:00Z",
        "cash_gbp": 50.0 + amount,
        "total_value_gbp": 100.0 + amount,
    }
    result = reconstruct_historical_nav(
        export_path=export, account=current, history_loader=prices, previous_nav=prior.content
    )
    rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(result.content.decode()))}
    assert result.performance_eligible
    assert result.valuation_timing_verified
    assert float(rows["2026-01-09"]["SyntheticNAVGBP"]) == 100.0
    assert rows["2026-01-09"]["ObservedAt"] == "2026-01-09T20:00:00+00:00"
    assert float(rows["2026-01-09"]["ExternalFlowGBP"]) == 0.0
    assert float(rows["2026-01-12"]["ExternalFlowGBP"]) == amount
    expected_weight = (
        pd.Timestamp(current["fetched_at"]) - pd.Timestamp(event_time)
    ).total_seconds() / (
        pd.Timestamp(current["fetched_at"]) - pd.Timestamp(account["fetched_at"])
    ).total_seconds()
    assert float(rows["2026-01-12"]["WeightedExternalFlowGBP"]) == pytest.approx(
        amount * expected_weight
    )
    assert result.cash_flows.events[-1].accounting_date.isoformat() == "2026-01-12"
    for row in rows.values():
        if row["TWRWealth"]:
            assert float(row["TWRWealth"]) == pytest.approx(1.0)
        assert float(row["Drawdown"]) == pytest.approx(0.0)

    legacy_rows = list(csv.DictReader(io.StringIO(prior.content.decode())))
    legacy_output = io.StringIO()
    writer = csv.DictWriter(legacy_output, fieldnames=list(legacy_rows[0]))
    writer.writeheader()
    writer.writerows({**row, "ObservedAt": ""} for row in legacy_rows)
    legacy_result = reconstruct_historical_nav(
        export_path=export,
        account=current,
        history_loader=prices,
        previous_nav=legacy_output.getvalue().encode(),
    )
    legacy = list(csv.DictReader(io.StringIO(legacy_result.content.decode())))
    if event_time.startswith("2026-01-09"):
        assert not legacy_result.performance_eligible
        assert not legacy_result.valuation_timing_verified
        assert all(
            row["PerformanceStatus"] == "unverified_broker_observation_time" for row in legacy
        )
        assert all(
            row["DailyReturn"] == row["TWRWealth"] == row["Drawdown"] == "" for row in legacy
        )
        retained = next(row for row in legacy if row["Date"] == "2026-01-09")
        assert retained["ValuationSource"] == "broker_native"
        assert float(retained["SyntheticNAVGBP"]) == 100.0
        assert retained["ObservedAt"] == ""
    else:
        assert legacy_result.performance_eligible
        assert float(legacy[-1]["TWRWealth"]) == pytest.approx(1.0)


def test_cash_flow_at_midnight_observation_has_no_at_risk_time(tmp_path: Path) -> None:
    export = _export(tmp_path / "ledger.csv")
    ledger = pd.read_csv(export).fillna("").to_dict("records")
    ledger.append({**ledger[0], "ID": "midnight-flow", "Time (UTC)": "2026-01-06T00:00:00Z"})
    pd.DataFrame(ledger).to_csv(export, index=False)
    result = reconstruct_historical_nav(
        export_path=export,
        account={
            **_account(),
            "fetched_at": "2026-01-06T00:00:00Z",
            "cash_gbp": 150.0,
            "investments_value_gbp": 50.0,
            "total_value_gbp": 200.0,
        },
        history_loader=_history,
    )
    row = list(csv.DictReader(io.StringIO(result.content.decode())))[-1]
    assert result.performance_eligible
    assert float(row["ExternalFlowGBP"]) == 100.0
    assert float(row["WeightedExternalFlowGBP"]) == 0.0
    assert float(row["DailyReturn"]) == 0.0
    assert float(row["TWRWealth"]) == 1.0


def test_exact_isin_cross_listings_precede_guessed_provider_symbols() -> None:
    assert _candidate_symbols(
        "3LGP",
        "GBX",
        isin="XS2675292309",
    )[:3] == ("3LGP.L", "3LAL.L", "3LGE.L")
    assert _candidate_symbols(
        "TS3E",
        "EUR",
        isin="XS2399365043",
    )[:4] == ("TS3E.DE", "TS3E.L", "3TSM.L", "TSM3.L")
    assert (
        _candidate_symbols(
            "HY9H",
            "EUR",
            isin="US78392B1070",
        )[0]
        == "HY9H.F"
    )


def test_ledger_ticker_rename_beats_stale_reused_broker_display_ticker() -> None:
    days = pd.bdate_range("2026-08-17", "2026-08-19")
    cash_fx = pd.DataFrame({"GBP": 1.0, "USD": 1.3}, index=days)
    rows = pd.DataFrame(
        {
            "Action": ["Market buy"],
            "BusinessDate": pd.to_datetime(["2026-08-17"]),
            "TradePrice": [570.0],
            "Shares": [1.0],
            "TotalN": [570.0 / 1.3],
            "TotalCurrency": ["GBP"],
            "Ticker": ["CURRENT"],
        }
    )

    def history(symbol: str, _start, _end) -> pd.DataFrame:
        closes = {
            "STALE": [45.0, 46.0, 47.0],
            "CURRENT": [570.0, 575.0, 580.0],
        }
        if symbol not in closes:
            return pd.DataFrame()
        return pd.DataFrame(
            {
                "Close": closes[symbol],
                "Stock Splits": [0.0, 0.0, 0.0],
            },
            index=days,
        )

    symbol, prices, _ = _resolve_price_series(
        ticker="STALE",
        currency="USD",
        isin="US0000000009",
        rows=rows,
        start=days[0].date(),
        end=days[-1].date(),
        gbpusd=cash_fx["USD"],
        cash_fx=cash_fx,
        history_loader=history,
        allow_trade_only=False,
    )

    assert symbol == "CURRENT"
    assert prices.loc["2026-08-17"] == 570.0 / 1.3


def test_cross_listing_must_reconcile_to_broker_trade_economics() -> None:
    days = pd.bdate_range("2026-02-10", "2026-02-12")
    cash_fx = pd.DataFrame({"GBP": 1.0, "USD": 1.3}, index=days)
    rows = pd.DataFrame(
        {
            "Action": ["Market buy"],
            "BusinessDate": pd.to_datetime(["2026-02-10"]),
            "TradePrice": [13100.0],
            "Shares": [1.0],
            "TotalN": [131.0],
            "TotalCurrency": ["GBP"],
        }
    )

    def history(symbol: str, _start, _end) -> pd.DataFrame:
        if symbol != "3LAL.L":
            return pd.DataFrame()
        return pd.DataFrame(
            {
                "Close": [170.3, 175.5, 182.0],
                "Stock Splits": [0.0, 0.0, 0.0],
            },
            index=days,
        )

    symbol, prices, _ = _resolve_price_series(
        ticker="3LGP",
        currency="GBX",
        isin="XS2675292309",
        rows=rows,
        start=days[0].date(),
        end=days[-1].date(),
        gbpusd=cash_fx["USD"],
        cash_fx=cash_fx,
        history_loader=history,
        allow_trade_only=False,
    )

    assert symbol == "3LAL.L"
    assert prices.loc["2026-02-10"] == 131.0


def test_eur_market_history_is_reconciled_in_gbp() -> None:
    days = pd.bdate_range("2026-05-07", "2026-05-26")
    cash_fx = pd.DataFrame(
        {"GBP": 1.0, "EUR": 1.2},
        index=days,
    )
    rows = pd.DataFrame(
        {
            "Action": ["Market buy", "Market sell"],
            "BusinessDate": pd.to_datetime(["2026-05-07", "2026-05-26"]),
            "TradePrice": [960.0, 1200.0],
            "Shares": [1.0, 1.0],
            "TotalN": [800.0, 1000.0],
            "TotalCurrency": ["GBP", "GBP"],
        }
    )

    def history(symbol: str, _start, _end) -> pd.DataFrame:
        if symbol != "HY9H.F":
            return pd.DataFrame()
        return pd.DataFrame(
            {
                "Close": [960.0, 1080.0, 1200.0],
                "Stock Splits": [0.0, 0.0, 0.0],
            },
            index=pd.to_datetime(["2026-05-07", "2026-05-15", "2026-05-26"]),
        )

    symbol, prices, _ = _resolve_price_series(
        ticker="HY9H",
        currency="EUR",
        rows=rows,
        start=pd.Timestamp("2026-05-01").date(),
        end=pd.Timestamp("2026-05-26").date(),
        gbpusd=pd.Series(1.3, index=days),
        cash_fx=cash_fx,
        history_loader=history,
        allow_trade_only=False,
    )

    assert symbol == "HY9H.F"
    assert prices.loc["2026-05-07"] == 800.0
    assert prices.loc["2026-05-15"] == 900.0
    assert prices.loc["2026-05-26"] == 1000.0


def test_exact_listing_spreads_illiquid_gdr_return_across_market_dates(
    tmp_path: Path,
) -> None:
    export_path = tmp_path / "gdr.csv"
    pd.DataFrame(
        [
            {
                "Action": "Deposit",
                "Time (UTC)": "2026-05-07T08:00:00Z",
                "ID": "deposit",
                "Total": 1000.0,
                "Currency (Total)": "GBP",
                "Currency conversion fee": 0.0,
                "Currency (Currency conversion fee)": "",
                "Exchange rate": None,
                "Result": 0.0,
            },
            {
                "Action": "Market buy",
                "Time (UTC)": "2026-05-07T10:00:00Z",
                "ISIN": "US78392B1070",
                "Ticker": "HY9H",
                "Name": "SK hynix GDR 144A/Reg S 1",
                "ID": "buy",
                "No. of shares": 1.0,
                "Price / share": 1000.0,
                "Currency (Price / share)": "EUR",
                "Total": 800.0,
                "Currency (Total)": "GBP",
                "Currency conversion fee": 0.0,
                "Currency (Currency conversion fee)": "",
                "Exchange rate": None,
                "Result": 0.0,
            },
            {
                "Action": "Market sell",
                "Time (UTC)": "2026-05-12T10:00:00Z",
                "ISIN": "US78392B1070",
                "Ticker": "HY9H",
                "Name": "SK hynix GDR 144A/Reg S 1",
                "ID": "sell",
                "No. of shares": 1.0,
                "Price / share": 1200.0,
                "Currency (Price / share)": "EUR",
                "Total": 960.0,
                "Currency (Total)": "GBP",
                "Currency conversion fee": 0.0,
                "Currency (Currency conversion fee)": "",
                "Exchange rate": None,
                "Result": 0.0,
            },
        ]
    ).to_csv(export_path, index=False)
    days = pd.bdate_range("2026-05-07", "2026-05-13")

    def history(symbol: str, _start, _end) -> pd.DataFrame:
        if symbol == "GBPUSD=X":
            return pd.DataFrame(
                {"Close": 1.3, "Stock Splits": 0.0},
                index=days,
            )
        if symbol == "GBPEUR=X":
            return pd.DataFrame(
                {"Close": 1.25, "Stock Splits": 0.0},
                index=days,
            )
        if symbol == "HY9H.F":
            return pd.DataFrame(
                {
                    "Close": [1000.0, 1100.0, 1150.0, 1200.0, 1200.0],
                    "Stock Splits": 0.0,
                },
                index=days,
            )
        return pd.DataFrame()

    result = reconstruct_historical_nav(
        export_path=export_path,
        account={
            "fetched_at": "2026-05-13T20:00:00Z",
            "total_value_gbp": 1160.0,
            "cash_gbp": 1160.0,
            "investments_value_gbp": 0.0,
            "positions": [],
        },
        history_loader=history,
    )
    rows = list(csv.DictReader(io.StringIO(result.content.decode())))
    returns = [float(row["DailyReturn"]) for row in rows if row["DailyReturn"]]

    assert result.symbols == {"isin:US78392B1070": "HY9H.F"}
    assert max(returns) < 0.1
    assert float(rows[-1]["TWRWealth"]) == 1.16


def test_post_sale_close_cannot_confirm_a_missing_sale_day_quote(tmp_path: Path) -> None:
    export_path = tmp_path / "closed.csv"
    pd.DataFrame(
        [
            {
                "Action": "Deposit",
                "Time (UTC)": "2026-01-02T08:00:00Z",
                "ID": "deposit",
                "Total": 100.0,
                "Currency (Total)": "GBP",
                "Currency conversion fee": 0.0,
                "Result": 0.0,
            },
            {
                "Action": "Market buy",
                "Time (UTC)": "2026-01-05T15:00:00Z",
                "ISIN": "US0000000002",
                "Ticker": "CLOSED",
                "Name": "Closed Corp",
                "ID": "buy",
                "No. of shares": 10.0,
                "Price / share": 10.0,
                "Currency (Price / share)": "USD",
                "Total": 50.0,
                "Currency (Total)": "GBP",
            },
            {
                "Action": "Market sell",
                "Time (UTC)": "2026-01-06T15:00:00Z",
                "ISIN": "US0000000002",
                "Ticker": "CLOSED",
                "Name": "Closed Corp",
                "ID": "sell",
                "No. of shares": 10.0,
                "Price / share": 12.0,
                "Currency (Price / share)": "USD",
                "Total": 60.0,
                "Currency (Total)": "GBP",
            },
        ]
    ).to_csv(export_path, index=False)
    days = pd.bdate_range("2026-01-02", "2026-01-16")
    cache = HistoricalListingCache(tmp_path / "listings")

    def history(symbol: str, _start, end) -> pd.DataFrame:
        if symbol == "GBPUSD=X":
            return pd.DataFrame(
                {"Close": 2.0, "Stock Splits": 0.0},
                index=days,
            )
        if symbol == "CLOSED":
            return pd.DataFrame(
                {
                    "Close": [10.0, 12.0],
                    "Stock Splits": [0.0, 0.0],
                },
                index=pd.to_datetime(["2026-01-05", "2026-01-07"]),
            ).loc[: pd.Timestamp(end)]
        return pd.DataFrame()

    result = reconstruct_historical_nav(
        export_path=export_path,
        account={
            "fetched_at": "2026-01-16T20:00:00Z",
            "total_value_gbp": 110.0,
            "cash_gbp": 110.0,
            "investments_value_gbp": 0.0,
            "positions": [],
        },
        history_loader=history,
        listing_cache=cache,
    )

    assert result.stale_prices == ()
    assert result.symbols == {"isin:US0000000002": "CLOSED"}
    assert not list(cache.directory.glob("*.json"))


@pytest.mark.parametrize("split", [10.0, 1.25, 1.05])
def test_post_sale_split_preserves_daily_nav_returns_and_drawdown(
    tmp_path: Path, split: float
) -> None:
    export_path = tmp_path / "forward-split.csv"
    pd.DataFrame(
        [
            {
                "Action": "Deposit",
                "Time (UTC)": "2026-01-02T08:00:00Z",
                "ID": "deposit",
                "Total": 100.0,
                "Currency (Total)": "GBP",
                "Currency conversion fee": 0.0,
                "Result": 0.0,
            },
            {
                "Action": "Market buy",
                "Time (UTC)": "2026-01-05T15:00:00Z",
                "ISIN": "US0000000003",
                "Ticker": "FORWARD",
                "Name": "Forward Split Corp",
                "ID": "buy",
                "No. of shares": 1.0,
                "Price / share": 100.0,
                "Currency (Price / share)": "USD",
                "Total": 100.0,
                "Currency (Total)": "GBP",
            },
            {
                "Action": "Market sell",
                "Time (UTC)": "2026-01-06T15:00:00Z",
                "ISIN": "US0000000003",
                "Ticker": "FORWARD",
                "Name": "Forward Split Corp",
                "ID": "sell",
                "No. of shares": 1.0,
                "Price / share": 120.0,
                "Currency (Price / share)": "USD",
                "Total": 120.0,
                "Currency (Total)": "GBP",
            },
        ]
    ).to_csv(export_path, index=False)
    days = pd.bdate_range("2026-01-02", "2026-01-12")
    requested_ends = []

    def replay(factor: float):
        def history(symbol: str, _start, end) -> pd.DataFrame:
            if symbol == "GBPUSD=X":
                return pd.DataFrame({"Close": 1.0}, index=days)
            if symbol == "FORWARD":
                requested_ends.append(end)
                return pd.DataFrame(
                    {
                        "Close": [100.0 / factor, 120.0 / factor, 115.0 / factor],
                        "Stock Splits": [0.0, 0.0, factor if factor != 1.0 else 0.0],
                    },
                    index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-09"]),
                ).loc[: pd.Timestamp(end)]
            return pd.DataFrame()

        result = reconstruct_historical_nav(
            export_path=export_path,
            account={
                "fetched_at": "2026-01-12T20:00:00Z",
                "total_value_gbp": 120.0,
                "cash_gbp": 120.0,
                "investments_value_gbp": 0.0,
                "positions": [],
            },
            history_loader=history,
        )
        assert result.symbols == {"isin:US0000000003": "FORWARD"}
        assert result.performance_eligible
        return [
            (row["Date"], row["SyntheticNAVGBP"], row["DailyReturn"], row["Drawdown"])
            for row in csv.DictReader(io.StringIO(result.content.decode()))
        ]

    assert replay(split) == replay(1.0)
    assert requested_ends == [days[-1].date()] * 2


@pytest.mark.parametrize("notional", [0.0, 50.0])
@pytest.mark.parametrize(("close", "split_gain"), [(6.0, 10.0), (0.0, 0.0), (None, 0.0)])
def test_split_while_held_restores_pre_split_prices_only(
    tmp_path: Path, close: float | None, split_gain: float, notional: float
) -> None:
    path = _export(tmp_path / "held-split.csv")
    ledger = pd.read_csv(path).to_dict("records")
    for leg, shares in [("close", 10.0), ("open", 20.0)]:
        ledger.append(
            {
                **ledger[1],
                "Action": f"Stock split {leg}",
                "Time (UTC)": "2026-01-06T10:00:00Z",
                "ID": leg,
                "No. of shares": shares,
                "Price / share": 2 * notional / shares,
                "Total": notional,
                "Currency (Total)": "GBP",
            }
        )
    pd.DataFrame(ledger).to_csv(path, index=False)

    def history(symbol, start, end):
        frame = _history(symbol, start, end)
        if symbol == "AAA":
            frame["Close"] = [5.0, close]
            frame["Stock Splits"] = [0.0, 2.0]
        return frame

    account = {**_account(quantity=20.0), "fetched_at": "2026-01-07T20:00:00Z"}
    account["positions"][0]["current_value_gbp"] = 60.0
    result = reconstruct_historical_nav(
        export_path=path,
        account=account,
        history_loader=history,
    )
    rows = list(csv.DictReader(io.StringIO(result.content.decode())))
    assert result.cash_flows.verified
    assert result.performance_eligible
    assert float(rows[2]["ExternalFlowGBP"]) == 0
    assert [float(row["SyntheticNAVGBP"]) for row in rows] == [100, 100, 100 + split_gain, 110]
    assert [float(row["DailyReturn"]) for row in rows[1:]] == [
        0,
        split_gain / 100,
        (10 - split_gain) / 100,
    ]
    assert [result.securities.securities[0].at(i) for i in range(4)] == [0, 0, split_gain, 10]


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"Total": 50.01},
        {"Currency (Total)": "USD"},
        {"Currency (Total)": "GBp"},
        {"Currency (Total)": ""},
        {"ISIN": "US0000000002"},
        {"Time (UTC)": "2026-01-06T10:00:01Z"},
        {"No. of shares": 2},
        {"No. of shares": 0},
        {"Price / share": 55},
        {"Action": "Stock split open"},
        {"Currency conversion fee": 0.01},
        {"Withholding tax": 0.02},
        {"Withholding tax": "unreadable"},
        {"Result": -1},
    ],
)
def test_reverse_split_totals_require_unambiguous_noncash_pair(tmp_path, change):
    path = _export(tmp_path / "split.csv")
    buy = pd.read_csv(path).iloc[1].to_dict()
    split = {
        **buy,
        "Time (UTC)": "2026-01-06T10:00:00Z",
        "Currency (Total)": "GBP",
        "Currency conversion fee": None,
        "Withholding tax": None,
        "Result": None,
    }
    opening = {
        **split,
        "ID": "open",
        "Action": "Stock split open",
        "No. of shares": 2,
        "Price / share": 50,
    }
    closing = {**split, "ID": "close", "Action": "Stock split close", **change}
    pd.DataFrame([buy, opening, closing]).to_csv(path, index=False)
    trades = _trade_columns(load_transactions([path]))
    events = ledger_events(trades, [])[1:]
    assert all(event.cash == 0 and not event.external for event in events)
    assert all(event.unmapped == bool(change) for event in events)
    if not change:
        assert [event.quantity for event in events] == [2, -10]
        assert ledger_events(trades.iloc[:2], [])[-1].unmapped
        ambiguous = pd.concat([trades, trades.iloc[-1:]])
        assert all(event.unmapped for event in ledger_events(ambiguous, [])[1:])


def test_reconstructs_cash_flow_adjusted_history_and_broker_native_terminal_point(
    tmp_path: Path,
) -> None:
    result = reconstruct_historical_nav(
        export_path=_export(tmp_path / "export.csv"),
        account=_account(),
        history_loader=_history,
    )

    rows = list(csv.DictReader(io.StringIO(result.content.decode())))
    assert result.observations == 3
    assert result.symbols == {"isin:US0000000001": "AAA"}
    assert rows[0]["ExternalFlowGBP"] == "100.00000000"
    assert rows[-1]["SyntheticNAVGBP"] == "110.00000000"
    assert rows[-1]["ValuationSource"] == "broker_native"
    assert float(rows[-1]["DailyReturn"]) == 0.1
    assert float(rows[-1]["TWRWealth"]) == 1.1


def test_reconstruction_fails_when_ledger_does_not_explain_live_quantity(
    tmp_path: Path,
) -> None:
    try:
        reconstruct_historical_nav(
            export_path=_export(tmp_path / "export.csv"),
            account=_account(quantity=11.0),
            history_loader=_history,
        )
    except HistoricalNavError as exc:
        assert "terminal quantity" in str(exc)
    else:
        raise AssertionError("partial transaction history must fail loudly")


def test_cash_only_broker_adjustments_are_pnl_not_external_flows(tmp_path: Path) -> None:
    path = _export(tmp_path / "export.csv")
    frame = pd.read_csv(path)
    frame.loc[len(frame)] = {
        "Action": "ADR Fee",
        "Time (UTC)": "2026-01-06T12:00:00Z",
        "No. of shares": 3.0,
        "ID": "fee-1",
        "Total": -0.25,
    }
    frame.to_csv(path, index=False)
    account = _account()
    account["cash_gbp"] = 49.75
    account["total_value_gbp"] = 109.75

    result = reconstruct_historical_nav(
        export_path=path,
        account=account,
        history_loader=_history,
    )
    rows = list(csv.DictReader(io.StringIO(result.content.decode())))

    assert rows[-1]["ExternalFlowGBP"] == "0.00000000"
    assert rows[-1]["CashGBP"] == "49.75000000"


def test_trade_total_is_fee_inclusive_and_not_deducted_twice(tmp_path: Path) -> None:
    path = _export(tmp_path / "export.csv")
    frame = pd.read_csv(path)
    frame.loc[frame["Action"].eq("Market buy"), "Currency conversion fee"] = 1.0
    frame.loc[frame["Action"].eq("Market buy"), "Total"] = 51.0
    frame.to_csv(path, index=False)
    account = _account()
    account["cash_gbp"] = 49.0
    account["total_value_gbp"] = 109.0

    result = reconstruct_historical_nav(
        export_path=path,
        account=account,
        history_loader=_history,
    )
    rows = list(csv.DictReader(io.StringIO(result.content.decode())))

    assert rows[-1]["CashGBP"] == "49.00000000"
    assert result.terminal_cash_gap_gbp == 0.0


def test_unexported_cash_events_suppress_performance_instead_of_guessing(
    tmp_path: Path,
) -> None:
    account = _account()
    account["cash_gbp"] = 40.0
    account["total_value_gbp"] = 100.0

    result = reconstruct_historical_nav(
        export_path=_export(tmp_path / "export.csv"),
        account=account,
        history_loader=_history,
    )
    rows = list(csv.DictReader(io.StringIO(result.content.decode())))

    assert result.broker_anchor_cash_adjustment_gbp == -10.0
    assert result.performance_eligible is False
    assert rows[0]["CashGBP"] == "100.00000000"
    assert rows[-1]["CashGBP"] == "40.00000000"
    assert rows[-1]["SyntheticNAVGBP"] == "100.00000000"
    assert all(row["DailyReturn"] == "" for row in rows)
    assert all(row["TWRWealth"] == "" for row in rows)
    assert all(row["Drawdown"] == "" for row in rows)


def test_two_pence_cumulative_cash_rounding_remains_performance_eligible(
    tmp_path: Path,
) -> None:
    account = _account()
    account["cash_gbp"] = 50.02
    account["total_value_gbp"] = 110.02

    result = reconstruct_historical_nav(
        export_path=_export(tmp_path / "export.csv"),
        account=account,
        history_loader=_history,
    )

    assert round(result.terminal_cash_gap_gbp, 2) == 0.02
    assert result.performance_eligible is True


def test_official_wallet_transfer_completes_cash_history(tmp_path: Path) -> None:
    account = _account()
    account["cash_gbp"] = 40.0
    account["total_value_gbp"] = 100.0
    sidecar = tmp_path / "cash_transactions.json"
    sidecar.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "type": "TRANSFER",
                        "amount": -10.0,
                        "currency": "GBP",
                        "reference": "transfer-1",
                        "dateTime": "2026-01-06T10:00:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    result = reconstruct_historical_nav(
        export_path=_export(tmp_path / "export.csv"),
        account=account,
        history_loader=_history,
        cash_transactions_path=sidecar,
    )
    rows = list(csv.DictReader(io.StringIO(result.content.decode())))

    assert result.terminal_cash_gap_gbp == 0.0
    assert result.performance_eligible is True
    assert rows[-1]["ExternalFlowGBP"] == "-10.00000000"
    assert rows[-1]["DailyReturn"] != ""


def test_official_wallet_transfer_already_in_csv_is_not_counted_twice(
    tmp_path: Path,
) -> None:
    path = _export(tmp_path / "export.csv")
    frame = pd.read_csv(path)
    frame.loc[len(frame)] = {
        "Action": "Withdrawal",
        "Time (UTC)": "2026-01-06T10:00:00Z",
        "ID": "withdrawal-1",
        "Total": -10.0,
    }
    frame.to_csv(path, index=False)
    sidecar = tmp_path / "cash_transactions.json"
    sidecar.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "type": "TRANSFER",
                        "amount": -10.0,
                        "currency": "GBP",
                        "reference": "same-transfer-1",
                        "dateTime": "2026-01-06T10:00:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    account = _account()
    account["cash_gbp"] = 40.0
    account["total_value_gbp"] = 100.0

    result = reconstruct_historical_nav(
        export_path=path,
        account=account,
        history_loader=_history,
        cash_transactions_path=sidecar,
    )
    rows = list(csv.DictReader(io.StringIO(result.content.decode())))

    assert result.terminal_cash_gap_gbp == 0.0
    assert result.performance_eligible is True
    assert rows[-1]["ExternalFlowGBP"] == "-10.00000000"


def test_wallet_conversion_and_usd_settlement_are_not_external_gbp_flows(
    tmp_path: Path,
) -> None:
    path = _export(tmp_path / "export.csv")
    frame = pd.read_csv(path)
    buy = frame["Action"].eq("Market buy")
    frame.loc[buy, "Exchange rate"] = 1.0
    frame.loc[buy, "Total"] = 100.0
    frame.loc[buy, "Currency (Total)"] = "USD"
    frame.to_csv(path, index=False)
    sidecar = tmp_path / "cash_transactions.json"
    sidecar.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "type": "WITHDRAW",
                        "amount": -50.0,
                        "currency": "GBP",
                        "reference": "conversion-from-gbp",
                        "dateTime": "2026-01-05T14:00:00Z",
                    },
                    {
                        "type": "DEPOSIT",
                        "amount": 100.0,
                        "currency": "USD",
                        "reference": "conversion-to-usd",
                        "dateTime": "2026-01-05T14:00:00Z",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    result = reconstruct_historical_nav(
        export_path=path,
        account=_account(),
        history_loader=_history,
        cash_transactions_path=sidecar,
    )
    rows = list(csv.DictReader(io.StringIO(result.content.decode())))

    assert result.performance_eligible is True
    assert result.terminal_cash_gap_gbp == 0.0
    assert rows[1]["CashGBP"] == "50.00000000"
    assert rows[1]["ExternalFlowGBP"] == "0.00000000"
    assert rows[-1]["MarketValueGBP"] == "60.00000000"


def test_reconstruction_preserves_reported_broker_total_and_explicit_residual(
    tmp_path: Path,
) -> None:
    from trading_max.analytics.nav import append_valuation

    export = _export(tmp_path / "export.csv")
    baseline = reconstruct_historical_nav(
        export_path=export,
        account=_account(),
        history_loader=_history,
    )
    appended = append_valuation(
        baseline.content.decode(),
        date="2026-01-06",
        value="110.03",
        cash="50.00",
        invested="60.00",
        observed_at="2026-01-06T20:00:00Z",
    )
    rebuilt = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "total_value_gbp": 110.03},
        history_loader=_history,
        previous_nav=appended,
    )

    appended_last = list(csv.DictReader(io.StringIO(appended.decode())))[-1]
    rebuilt_last = list(csv.DictReader(io.StringIO(rebuilt.content.decode())))[-1]
    for row in (appended_last, rebuilt_last):
        assert row["ValuationSource"] == "broker_native"
        assert row["CashGBP"] == "50.00000000"
        assert row["MarketValueGBP"] == "60.00000000"
        assert row["SyntheticNAVGBP"] == "110.03000000"
        assert row["BrokerResidualGBP"] == "0.03000000"
    assert rebuilt.terminal_broker_residual_gbp == pytest.approx(0.03)
    assert rebuilt.performance_eligible is True
    assert float(rebuilt_last["DailyReturn"]) == pytest.approx(0.1003)
    assert float(rebuilt_last["TWRWealth"]) == pytest.approx(1.1003)


@pytest.mark.parametrize(
    ("total", "cash", "invested", "accepted"),
    [
        ("10.00", "1.05", "8.97", True),
        ("10.00", "1.01", "8.97", True),
        ("10.00", "1.0501", "8.97", False),
        ("10.00", "1.0099", "8.97", False),
        ("100.00", "40.05", "60.00", True),
        ("100.00", "39.95", "60.00", True),
        ("100.00", "40.0501", "60.00", False),
        ("100.00", "39.9499", "60.00", False),
    ],
)
def test_terminal_rebuild_uses_shared_decimal_tolerance(
    tmp_path: Path,
    total: str,
    cash: str,
    invested: str,
    accepted: bool,
) -> None:
    account = {
        **_account(),
        "total_value_gbp": total,
        "cash_gbp": cash,
        "investments_value_gbp": invested,
    }
    if accepted:
        result = reconstruct_historical_nav(
            export_path=_export(tmp_path / "export.csv"),
            account=account,
            history_loader=_history,
        )
        last = list(csv.DictReader(io.StringIO(result.content.decode())))[-1]
        assert float(last["SyntheticNAVGBP"]) == float(total)
    else:
        with pytest.raises(
            HistoricalNavError, match="terminal broker valuation does not reconcile"
        ):
            reconstruct_historical_nav(
                export_path=_export(tmp_path / "export.csv"),
                account=account,
                history_loader=_history,
            )


def test_ingestion_append_and_cross_day_rebuilds_keep_exact_high_precision_decimal(
    tmp_path: Path,
) -> None:
    from trading_max.analytics.accounts import account_snapshot_metrics
    from trading_max.analytics.nav import append_valuation
    from trading_max.ingestion.brokers.trading212 import snapshot_from_payload

    export = _export(tmp_path / "export.csv")
    payload = {
        "fetched_at": "2026-01-07T20:00:00Z",
        "account_summary": {
            "currency": "GBP",
            "totalValue": "100.000012",
            "cash": {"availableToTrade": "40.050012006"},
            "investments": {
                "currentValue": "60",
                "totalCost": "50",
                "realizedProfitLoss": "0",
                "unrealizedProfitLoss": "10",
            },
        },
        "positions": [
            {
                "instrument": {"ticker": "AAA_US_EQ", "isin": "US0000000001", "currency": "USD"},
                "quantity": "10",
                "currentPrice": "12",
                "walletImpact": {
                    "currentValue": "60",
                    "totalCost": "50",
                    "unrealizedProfitLoss": "10",
                },
            }
        ],
    }
    snap = snapshot_from_payload("invest", "live", payload)
    metrics = account_snapshot_metrics("invest", snap)
    baseline = reconstruct_historical_nav(
        export_path=export, account=_account(), history_loader=_history
    )
    appended = append_valuation(
        baseline.content.decode(),
        date="2026-01-07",
        value=metrics.total_value_gbp,
        cash=metrics.cash_gbp,
        invested=metrics.investments_value_gbp,
        observed_at="2026-01-07T20:00:00Z",
        validate_components=True,
    )
    appended_last = list(csv.DictReader(io.StringIO(appended.decode())))[-1]
    assert appended_last["CashGBP"] == "40.050012006"
    assert appended_last["SyntheticNAVGBP"] == "100.00001200"
    assert appended_last["BrokerResidualGBP"] == "-0.050000006"

    rebuilt_next_day = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-08T20:00:00Z"},
        history_loader=_history,
        previous_nav=appended,
    )
    rebuilt_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(rebuilt_next_day.content.decode()))
    }
    assert rebuilt_rows["2026-01-07"]["CashGBP"] == "40.050012006"
    assert rebuilt_rows["2026-01-07"]["SyntheticNAVGBP"] == "100.00001200"
    assert rebuilt_rows["2026-01-07"]["BrokerResidualGBP"] == "-0.050000006"

    rebuilt_again = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-09T20:00:00Z"},
        history_loader=_history,
        previous_nav=rebuilt_next_day.content,
    )
    rebuilt_again_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(rebuilt_again.content.decode()))
    }
    assert rebuilt_again_rows["2026-01-07"]["CashGBP"] == "40.050012006"
    assert rebuilt_again_rows["2026-01-07"]["BrokerResidualGBP"] == "-0.050000006"


def test_quantized_legacy_row_verifies_against_original_snapshot_only(tmp_path: Path) -> None:
    export = _export(tmp_path / "export.csv")
    legacy_quantized = (
        b"Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        b"WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        b"ValuationSource,ObservedAt,PerformanceStatus\n"
        b"2026-01-07,40.05001201,60.00000000,100.00001200,0.00000000,"
        b"0.00000000,0.000000000000,1.000000000000,0.000000000000,"
        b"broker_native,2026-01-07T20:00:00+00:00,eligible\n"
    )
    with pytest.raises(HistoricalNavError, match="previous broker valuation does not reconcile"):
        reconstruct_historical_nav(
            export_path=export,
            account={**_account(), "fetched_at": "2026-01-08T20:00:00Z"},
            history_loader=_history,
            previous_nav=legacy_quantized,
        )

    original_snapshot = [
        {
            "fetched_at": "2026-01-07T20:00:00Z",
            "account_summary": {
                "currency": "GBP",
                "totalValue": "100.000012",
                "cash": {"availableToTrade": "40.050012006"},
                "investments": {"currentValue": "60"},
            },
        }
    ]
    rebuilt = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-08T20:00:00Z"},
        history_loader=_history,
        previous_nav=legacy_quantized,
        broker_observations=original_snapshot,
    )
    rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(rebuilt.content.decode()))}
    assert rows["2026-01-07"]["CashGBP"] == "40.050012006"
    assert rows["2026-01-07"]["SyntheticNAVGBP"] == "100.00001200"
    assert rows["2026-01-07"]["BrokerResidualGBP"] == "-0.050000006"


def test_gbpusd_timeout_converts_to_historical_nav_error_and_control_errors_propagate(
    tmp_path: Path,
) -> None:
    from trading_max.application.errors import PublicationCancelled, WorkerShutdown
    from trading_max.infrastructure.job_queue import QueueConflict

    export = _export(tmp_path / "export.csv")

    def timeout_loader(_symbol, _start, _end):
        raise TimeoutError("fx request timed out")

    with pytest.raises(HistoricalNavError, match="GBPUSD history is unavailable"):
        reconstruct_historical_nav(
            export_path=export,
            account=_account(),
            history_loader=timeout_loader,
        )

    for control_exc in (
        WorkerShutdown("stop"),
        PublicationCancelled("cancel"),
        QueueConflict("lost lease"),
    ):

        def raise_control(_symbol, _start, _end, exc=control_exc):
            raise exc

        with pytest.raises(type(control_exc)):
            reconstruct_historical_nav(
                export_path=export,
                account=_account(),
                history_loader=raise_control,
            )


def test_raw_broker_evidence_takes_precedence_over_legacy_metrics_and_keeps_peer_ambiguity(
    tmp_path: Path,
) -> None:
    export = _export(tmp_path / "export.csv")
    v6_pie_row = (
        b"Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        b"WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        b"ValuationSource,ObservedAt,PerformanceStatus\n"
        b"2026-01-07,50.03000000,63.00000000,113.00000000,0.00000000,"
        b"0.00000000,0.000000000000,1.000000000000,0.000000000000,"
        b"broker_native,2026-01-07T20:00:00+00:00,eligible\n"
    )
    raw_pie_original = {
        "fetched_at_utc": "2026-01-07T20:00:00Z",
        "account_summary": {
            "currency": "GBP",
            "totalValue": "113.00",
            "cash": {"availableToTrade": "50.00", "reservedForOrders": "0", "inPies": "0.03"},
            "investments": {"currentValue": "63.00"},
        },
    }
    legacy_v1311_metrics = {
        "fetched_at": "2026-01-07T20:00:00Z",
        "total_value_gbp": "113.00",
        "cash_gbp": "50.03",
        "investments_value_gbp": "63.00",
    }

    rebuilt = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-08T20:00:00Z"},
        history_loader=_history,
        previous_nav=v6_pie_row,
        broker_observations=[legacy_v1311_metrics, raw_pie_original],
    )
    rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(rebuilt.content.decode()))}
    assert rows["2026-01-07"]["CashGBP"] == "50.00000000"
    assert rows["2026-01-07"]["MarketValueGBP"] == "63.00000000"
    assert rows["2026-01-07"]["SyntheticNAVGBP"] == "113.00000000"
    assert rows["2026-01-07"]["BrokerResidualGBP"] == "0.00000000"

    conflicting_raw_original = {
        "fetched_at_utc": "2026-01-07T20:00:00Z",
        "account_summary": {
            "currency": "GBP",
            "totalValue": "113.00",
            "cash": {"availableToTrade": "50.03", "reservedForOrders": "0", "inPies": "0"},
            "investments": {"currentValue": "63.00"},
        },
    }
    ambiguous = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-08T20:00:00Z"},
        history_loader=_history,
        previous_nav=v6_pie_row,
        broker_observations=[raw_pie_original, conflicting_raw_original, legacy_v1311_metrics],
    )
    ambiguous_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(ambiguous.content.decode()))
    }
    assert ambiguous_rows["2026-01-07"]["CashGBP"] == "50.03000000"
    assert ambiguous_rows["2026-01-07"]["BrokerResidualGBP"] == "-0.03000000"

    legacy_quantized = (
        b"Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        b"WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        b"ValuationSource,ObservedAt,PerformanceStatus\n"
        b"2026-01-07,40.05001201,60.00000000,100.00001200,0.00000000,"
        b"0.00000000,0.000000000000,1.000000000000,0.000000000000,"
        b"broker_native,2026-01-07T20:00:00+00:00,eligible\n"
    )
    metrics_only = [
        {
            "fetched_at": "2026-01-07T20:00:00Z",
            "total_value_gbp": "100.000012",
            "cash_gbp": "40.050012006",
            "investments_value_gbp": "60",
        }
    ]
    recovered = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-08T20:00:00Z"},
        history_loader=_history,
        previous_nav=legacy_quantized,
        broker_observations=metrics_only,
    )
    recovered_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(recovered.content.decode()))
    }
    assert recovered_rows["2026-01-07"]["CashGBP"] == "40.050012006"
    assert recovered_rows["2026-01-07"]["BrokerResidualGBP"] == "-0.050000006"


def test_v6_overwritten_terminal_total_restores_original_total_and_residual(
    tmp_path: Path,
) -> None:
    from datetime import date

    export = _export(tmp_path / "export.csv")
    v6_overwritten = (
        b"Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        b"WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        b"ValuationSource,ObservedAt,PerformanceStatus\n"
        b"2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,"
        b"0.00000000,0.100000000000,1.100000000000,0.000000000000,"
        b"broker_native,2026-01-06T20:00:00+00:00,eligible\n"
    )
    original_snapshot = {
        "fetched_at_utc": "2026-01-06T20:00:00Z",
        "account_summary": {
            "currency": "GBP",
            "totalValue": "110.03",
            "cash": {"availableToTrade": "50.00", "reservedForOrders": "0", "inPies": "0"},
            "investments": {"currentValue": "60.00"},
        },
    }
    calls: list[tuple[date, str | None]] = []

    def observe(day_val: date, obs: str | None):
        calls.append((day_val, obs))
        return [original_snapshot]

    restored = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-12T20:00:00Z", "total_value_gbp": "110.03"},
        history_loader=_history,
        previous_nav=v6_overwritten,
        broker_observations=observe,
    )
    assert calls == [(date(2026, 1, 6), "2026-01-06T20:00:00+00:00")]
    rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(restored.content.decode()))}
    assert rows["2026-01-06"]["CashGBP"] == "50.00000000"
    assert rows["2026-01-06"]["MarketValueGBP"] == "60.00000000"
    assert rows["2026-01-06"]["SyntheticNAVGBP"] == "110.03000000"
    assert rows["2026-01-06"]["BrokerResidualGBP"] == "0.03000000"
    assert float(rows["2026-01-06"]["TWRWealth"]) == pytest.approx(1.1003)

    calls.clear()
    rebuilt_v7 = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-13T20:00:00Z", "total_value_gbp": "110.03"},
        history_loader=_history,
        previous_nav=restored.content,
        broker_observations=observe,
    )
    assert calls == []
    v7_rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(rebuilt_v7.content.decode()))}
    assert v7_rows["2026-01-06"]["SyntheticNAVGBP"] == "110.03000000"
    assert v7_rows["2026-01-06"]["BrokerResidualGBP"] == "0.03000000"

    unknown = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-12T20:00:00Z"},
        history_loader=_history,
        previous_nav=v6_overwritten,
        broker_observations=[],
    )
    unknown_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(unknown.content.decode()))
    }
    assert unknown_rows["2026-01-06"]["SyntheticNAVGBP"] == "110.00000000"
    assert unknown_rows["2026-01-06"]["BrokerResidualGBP"] == "0.00000000"

    unreconciled_snapshot = [
        {
            "fetched_at_utc": "2026-01-06T20:00:00Z",
            "account_summary": {
                "currency": "GBP",
                "totalValue": "110.99",
                "cash": {"availableToTrade": "50.00"},
                "investments": {"currentValue": "60.00"},
            },
        }
    ]
    rejected = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-12T20:00:00Z"},
        history_loader=_history,
        previous_nav=v6_overwritten,
        broker_observations=unreconciled_snapshot,
    )
    rejected_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(rejected.content.decode()))
    }
    assert rejected_rows["2026-01-06"]["SyntheticNAVGBP"] == "110.00000000"
    assert rejected_rows["2026-01-06"]["BrokerResidualGBP"] == "0.00000000"

    metrics_only = [
        {
            "fetched_at": "2026-01-06T20:00:00Z",
            "total_value_gbp": "110.03",
            "cash_gbp": "50.00",
            "investments_value_gbp": "60.00",
        }
    ]
    from_metrics = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-12T20:00:00Z"},
        history_loader=_history,
        previous_nav=v6_overwritten,
        broker_observations=metrics_only,
    )
    from_metrics_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(from_metrics.content.decode()))
    }
    assert from_metrics_rows["2026-01-06"]["SyntheticNAVGBP"] == "110.03000000"
    assert from_metrics_rows["2026-01-06"]["BrokerResidualGBP"] == "0.03000000"

    v6_replayed_cash = (
        b"Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        b"WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        b"ValuationSource,ObservedAt,PerformanceStatus\n"
        b"2026-01-06,50.03000000,60.00000000,110.03000000,0.00000000,"
        b"0.00000000,0.100300000000,1.100300000000,0.000000000000,"
        b"broker_native,2026-01-06T20:00:00+00:00,eligible\n"
    )
    restored_cash = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-12T20:00:00Z"},
        history_loader=_history,
        previous_nav=v6_replayed_cash,
        broker_observations=[original_snapshot],
    )
    restored_cash_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(restored_cash.content.decode()))
    }
    assert restored_cash_rows["2026-01-06"]["CashGBP"] == "50.00000000"
    assert restored_cash_rows["2026-01-06"]["SyntheticNAVGBP"] == "110.03000000"
    assert restored_cash_rows["2026-01-06"]["BrokerResidualGBP"] == "0.03000000"

    repaired_pie_row = (
        b"Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        b"WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        b"ValuationSource,ObservedAt,PerformanceStatus\n"
        b"2026-01-07,50.00000000,63.00000000,113.00000000,0.00000000,"
        b"0.00000000,0.000000000000,1.000000000000,0.000000000000,"
        b"broker_native,2026-01-07T20:00:00+00:00,eligible\n"
    )
    buggy_v1311_metrics_only = [
        {
            "fetched_at": "2026-01-07T20:00:00Z",
            "total_value_gbp": "113.00",
            "cash_gbp": "50.03",
            "investments_value_gbp": "63.00",
        }
    ]
    kept_repaired = reconstruct_historical_nav(
        export_path=export,
        account={**_account(), "fetched_at": "2026-01-12T20:00:00Z"},
        history_loader=_history,
        previous_nav=repaired_pie_row,
        broker_observations=buggy_v1311_metrics_only,
    )
    kept_rows = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(kept_repaired.content.decode()))
    }
    assert kept_rows["2026-01-07"]["CashGBP"] == "50.00000000"
    assert kept_rows["2026-01-07"]["BrokerResidualGBP"] == "0.00000000"


def test_tiered_and_flat_resolution_agree_for_same_second_conflicts_copies_and_missing_observed_at(
    tmp_path: Path,
) -> None:
    export = _export(tmp_path / "export.csv")

    def flat_prices(symbol: str, start, end) -> pd.DataFrame:
        dates = pd.bdate_range(start, end)
        if symbol == "GBPUSD=X":
            return pd.DataFrame({"Close": 2.0, "Stock Splits": 0.0}, index=dates)
        if symbol == "AAA":
            return pd.DataFrame({"Close": 12.0, "Stock Splits": 0.0}, index=dates)
        return pd.DataFrame()

    v6_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        "ValuationSource,ObservedAt,PerformanceStatus\n"
    )
    v6_no_observed_at = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,"
        + "0.00000000,0.000000000000,1.100000000000,0.000000000000,"
        + "broker_native,,eligible\n"
    ).encode()
    v6_with_observed_at = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,"
        + "0.00000000,0.000000000000,1.100000000000,0.000000000000,"
        + "broker_native,2026-01-06T20:00:00+00:00,eligible\n"
    ).encode()

    def raw_snap(ts: str, total: str) -> dict:
        return {
            "fetched_at_utc": ts,
            "account_summary": {
                "currency": "GBP",
                "totalValue": total,
                "cash": {"availableToTrade": "50.00", "reservedForOrders": "0", "inPies": "0"},
                "investments": {"currentValue": "60.00"},
            },
        }

    class _TieredStub:
        def __init__(self, local: list[dict], fb_raw: list[dict], fb_metrics: list[dict] = ()):
            self._local = local
            self._fb_raw = fb_raw
            self._fb_metrics = list(fb_metrics)
            self.prepared: list[frozenset] = []

        def local_observations(self, _day, _obs):
            return list(self._local)

        def prepare_fallback(self, dates):
            self.prepared.append(dates)

        def fallback_raw_observations(self, _day, _obs):
            return list(self._fb_raw)

        def fallback_metrics_observations(self, _day, _obs):
            return list(self._fb_metrics)

    def run_row(previous_nav: bytes, observations) -> dict[str, str]:
        rebuilt = reconstruct_historical_nav(
            export_path=export,
            account={
                **_account(),
                "fetched_at": "2026-01-12T20:00:00Z",
                "total_value_gbp": "110.03",
            },
            history_loader=flat_prices,
            previous_nav=previous_nav,
            broker_observations=observations,
        )
        return {row["Date"]: row for row in csv.DictReader(io.StringIO(rebuilt.content.decode()))}[
            "2026-01-06"
        ]

    orig_1900_11000 = raw_snap("2026-01-06T19:00:00Z", "110.00")
    orig_2000_11003 = raw_snap("2026-01-06T20:00:00Z", "110.03")
    orig_2000_11000 = raw_snap("2026-01-06T20:00:00Z", "110.00")

    for obs in (
        [orig_2000_11003],
        [orig_1900_11000, orig_2000_11003],
        _TieredStub(local=[orig_2000_11003], fb_raw=[orig_1900_11000]),
        _TieredStub(local=[orig_1900_11000, orig_2000_11003], fb_raw=[orig_1900_11000]),
        _TieredStub(local=[], fb_raw=[orig_1900_11000, orig_2000_11003]),
    ):
        row = run_row(v6_no_observed_at, obs)
        assert row["SyntheticNAVGBP"] == "110.00000000"
        assert row["BrokerResidualGBP"] == "0.00000000"
        assert row["DailyReturn"] == "0.000000000000"
        assert row["PerformanceStatus"] == "eligible"

    for obs in (
        [orig_2000_11000, orig_2000_11003],
        _TieredStub(local=[orig_2000_11003], fb_raw=[orig_2000_11000]),
        _TieredStub(local=[orig_2000_11000], fb_raw=[orig_2000_11003]),
        _TieredStub(local=[orig_2000_11000, orig_2000_11003], fb_raw=[]),
        _TieredStub(local=[], fb_raw=[orig_2000_11000, orig_2000_11003]),
    ):
        row = run_row(v6_with_observed_at, obs)
        assert row["SyntheticNAVGBP"] == "110.00000000"
        assert row["BrokerResidualGBP"] == "0.00000000"
        assert row["DailyReturn"] == "0.000000000000"
        assert row["PerformanceStatus"] == "eligible"

    for obs in (
        [orig_2000_11003, dict(orig_2000_11003), orig_1900_11000],
        _TieredStub(local=[orig_2000_11003, dict(orig_2000_11003)], fb_raw=[orig_1900_11000]),
        _TieredStub(
            local=[orig_2000_11003],
            fb_raw=[dict(orig_2000_11003), orig_1900_11000],
        ),
        _TieredStub(local=[], fb_raw=[orig_2000_11003, dict(orig_2000_11003), orig_1900_11000]),
    ):
        row = run_row(v6_with_observed_at, obs)
        assert row["SyntheticNAVGBP"] == "110.03000000"
        assert row["BrokerResidualGBP"] == "0.03000000"
        assert row["DailyReturn"] == "0.000272727273"
        assert row["PerformanceStatus"] == "eligible"


def test_deposit_only_gbp_reconstruction_and_continuity_into_first_trade(tmp_path: Path) -> None:
    day1_csv = tmp_path / "day1.csv"
    day1_csv.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n"
        "Deposit,2026-11-03 10:00:00,100.00,GBP,DEP-1\n"
        "Interest on cash,2026-11-04 10:00:00,2.00,GBP,INT-1\n"
        "Withdrawal,2026-11-05 10:00:00,-2.00,GBP,WDR-1\n",
        encoding="utf-8",
    )
    day1_account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
        "positions": [],
    }
    first = reconstruct_historical_nav(
        export_path=day1_csv,
        account=day1_account,
        history_loader=lambda *_args: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    first_rows = list(csv.DictReader(io.StringIO(first.content.decode())))
    assert [row["Date"] for row in first_rows] == ["2026-11-03", "2026-11-04", "2026-11-05"]
    assert first.symbols == {}
    assert first.performance_eligible is True
    assert first.cash_flows.verified is True
    assert [event.amount_gbp for event in first.cash_flows.events] == [100.0, -2.0]
    assert first_rows[0]["SyntheticNAVGBP"] == "100.00000000"
    assert first_rows[0]["ExternalFlowGBP"] == "100.00000000"
    assert first_rows[1]["SyntheticNAVGBP"] == "102.00000000"
    assert first_rows[1]["ExternalFlowGBP"] == "0.00000000"
    assert first_rows[2]["SyntheticNAVGBP"] == "100.00000000"
    assert first_rows[2]["ExternalFlowGBP"] == "-2.00000000"
    assert first_rows[2]["ValuationSource"] == "broker_native"
    assert all(row["PerformanceStatus"] == "eligible" for row in first_rows)

    day2_csv = tmp_path / "day2.csv"
    day2_csv.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Currency (Price / share),Exchange rate,Total,Currency (Total),"
        "Currency conversion fee,Result\n"
        "Deposit,2026-11-03 10:00:00,,,,DEP-1,,,,,100.00,GBP,0,\n"
        "Interest on cash,2026-11-04 10:00:00,,,,INT-1,,,,,2.00,GBP,0,\n"
        "Withdrawal,2026-11-05 10:00:00,,,,WDR-1,,,,,-2.00,GBP,0,\n"
        "Market buy,2026-11-06 10:00:00,US0000000001,AAA,Alpha,BUY-1,1,80.00,GBP,1,80.00,GBP,0,\n",
        encoding="utf-8",
    )
    day2_account = {
        "fetched_at": "2026-11-06T20:00:00Z",
        "total_value_gbp": 108.0,
        "cash_gbp": 20.0,
        "investments_value_gbp": 88.0,
        "positions": [
            {
                "ticker": "AAA",
                "isin": "US0000000001",
                "quantity": 1.0,
                "price_currency": "GBP",
            }
        ],
    }

    def loader(symbol: str, _start, _end) -> pd.DataFrame:
        if symbol == "GBPUSD=X":
            return pd.DataFrame(
                {"Close": [1.25, 1.25, 1.25, 1.25], "Stock Splits": [0.0, 0.0, 0.0, 0.0]},
                index=pd.to_datetime(["2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"]),
            )
        if symbol in {"AAA.L", "AAA"}:
            return pd.DataFrame(
                {"Close": [88.0], "Stock Splits": [0.0]},
                index=pd.to_datetime(["2026-11-06"]),
            )
        return pd.DataFrame()

    second = reconstruct_historical_nav(
        export_path=day2_csv,
        account=day2_account,
        history_loader=loader,
        previous_nav=first.content,
    )
    second_rows = list(csv.DictReader(io.StringIO(second.content.decode())))
    assert [row["Date"] for row in second_rows] == [
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
    ]
    assert second_rows[:3] == first_rows
    assert second_rows[3]["SyntheticNAVGBP"] == "108.00000000"
    assert second_rows[3]["ExternalFlowGBP"] == "0.00000000"
    assert float(second_rows[3]["DailyReturn"]) == pytest.approx(0.08)
    assert second.performance_eligible is True
    assert second.cash_flows.verified is True


def test_cash_only_branch_rejects_foreign_currency_and_non_cash_actions(
    tmp_path: Path,
) -> None:
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
        "positions": [],
    }
    fx_calls: list[str] = []

    def fail_if_called(symbol: str, _start, _end) -> pd.DataFrame:
        fx_calls.append(symbol)
        raise AssertionError("cash-only branch must not fetch FX")

    usd_csv = tmp_path / "usd-deposit.csv"
    usd_csv.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n"
        "Deposit,2026-11-02 10:00:00,125.00,USD,DEP-USD-1\n",
        encoding="utf-8",
    )
    with pytest.raises(HistoricalNavError, match="USD") as usd_exc:
        reconstruct_historical_nav(
            export_path=usd_csv,
            account=account,
            history_loader=fail_if_called,
        )
    assert usd_exc.value.code == "account.nav_cash_only_foreign_currency_unsupported"
    assert fx_calls == []

    mixed_csv = tmp_path / "mixed-deposit.csv"
    mixed_csv.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n"
        "Deposit,2026-11-02 10:00:00,100.00,GBP,DEP-GBP-1\n"
        "Deposit,2026-11-04 10:00:00,120.00,USD,DEP-USD-2\n",
        encoding="utf-8",
    )
    with pytest.raises(HistoricalNavError, match="USD") as mixed_exc:
        reconstruct_historical_nav(
            export_path=mixed_csv,
            account=account,
            history_loader=fail_if_called,
        )
    assert mixed_exc.value.code == "account.nav_cash_only_foreign_currency_unsupported"

    gbp_csv = tmp_path / "gbp-deposit.csv"
    gbp_csv.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n"
        "Deposit,2026-11-02 10:00:00,100.00,GBP,DEP-GBP-1\n",
        encoding="utf-8",
    )
    sidecar = tmp_path / "cash_transactions.json"
    sidecar.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "type": "DEPOSIT",
                        "dateTime": "2026-11-03T10:00:00Z",
                        "amount": 50.0,
                        "currency": "EUR",
                        "reference": "EUR-1",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(HistoricalNavError, match="EUR") as sidecar_exc:
        reconstruct_historical_nav(
            export_path=gbp_csv,
            account=account,
            cash_transactions_path=sidecar,
            history_loader=fail_if_called,
        )
    assert sidecar_exc.value.code == "account.nav_cash_only_foreign_currency_unsupported"

    for bad_ccy in ("GBp", "GBX", "gbp", "Gbp"):
        penny_csv = tmp_path / f"penny-{bad_ccy}.csv"
        penny_csv.write_text(
            "Action,Time (UTC),Total,Currency (Total),ID\n"
            "Deposit,2026-11-02 10:00:00,100.00,GBP,DEP-1\n"
            f"Deposit,2026-11-03 10:00:00,100.00,{bad_ccy},DEP-2\n"
            f"Withdrawal,2026-11-04 10:00:00,-100.00,{bad_ccy},WDR-1\n",
            encoding="utf-8",
        )
        with pytest.raises(HistoricalNavError, match=bad_ccy) as penny_exc:
            reconstruct_historical_nav(
                export_path=penny_csv,
                account=account,
                history_loader=fail_if_called,
            )
        assert penny_exc.value.code == "account.nav_cash_only_foreign_currency_unsupported"

    for sidecar_ccy, sidecar_ref in (
        ("USD", "DEP-GBP-1"),
        ("USD", "DEP-NEW"),
        ("GBp", "DEP-GBP-1"),
        ("GBX", "DEP-GBP-1"),
        ("gbp", "DEP-GBP-1"),
    ):
        dup_sidecar = tmp_path / f"sidecar-{sidecar_ccy}-{sidecar_ref}.json"
        dup_sidecar.write_text(
            json.dumps(
                {
                    "items": [
                        {
                            "type": "DEPOSIT",
                            "dateTime": "2026-11-02T10:00:00Z",
                            "amount": 120.0,
                            "currency": sidecar_ccy,
                            "reference": sidecar_ref,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(HistoricalNavError, match=sidecar_ccy) as dup_exc:
            reconstruct_historical_nav(
                export_path=gbp_csv,
                account=account,
                cash_transactions_path=dup_sidecar,
                history_loader=fail_if_called,
            )
        assert dup_exc.value.code == "account.nav_cash_only_foreign_currency_unsupported"

    gbp_sidecar = tmp_path / "sidecar-gbp-same-ref.json"
    gbp_sidecar.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "type": "DEPOSIT",
                        "dateTime": "2026-11-02T10:00:00Z",
                        "amount": 100.0,
                        "currency": "GBP",
                        "reference": "DEP-GBP-1",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    gbp_with_sidecar = reconstruct_historical_nav(
        export_path=gbp_csv,
        account=account,
        cash_transactions_path=gbp_sidecar,
        history_loader=fail_if_called,
    )
    assert gbp_with_sidecar.performance_eligible is True
    assert gbp_with_sidecar.cash_flows.verified is True
    assert [event.amount_gbp for event in gbp_with_sidecar.cash_flows.events] == [100.0]

    missing_identity_trades_csv = tmp_path / "missing-id-trades.csv"
    missing_identity_trades_csv.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Currency (Price / share),Exchange rate,Total,Currency (Total),"
        "Currency conversion fee,Result\n"
        "Deposit,2026-11-02 10:00:00,,,,DEP-1,,,,,100.00,GBP,0,\n"
        "Market buy,2026-11-03 10:00:00,,,,BUY-1,1,50.00,GBP,1,50.00,GBP,0,\n"
        "Market sell,2026-11-04 10:00:00,,,,SELL-1,1,50.00,GBP,1,50.00,GBP,0,\n",
        encoding="utf-8",
    )
    with pytest.raises(
        HistoricalNavError, match="broker export contains no security identities"
    ) as trade_exc:
        reconstruct_historical_nav(
            export_path=missing_identity_trades_csv,
            account=account,
            history_loader=fail_if_called,
        )
    assert trade_exc.value.code == "account.nav_reconstruction_failed"

    missing_identity_div_csv = tmp_path / "missing-id-dividend.csv"
    missing_identity_div_csv.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Currency (Price / share),Exchange rate,Total,Currency (Total),"
        "Currency conversion fee,Result\n"
        "Deposit,2026-11-02 10:00:00,,,,DEP-1,,,,,100.00,GBP,0,\n"
        "Dividend (Dividend),2026-11-03 10:00:00,,,,DIV-1,,,,,1.00,GBP,0,\n",
        encoding="utf-8",
    )
    with pytest.raises(HistoricalNavError, match="broker export contains no security identities"):
        reconstruct_historical_nav(
            export_path=missing_identity_div_csv,
            account=account,
            history_loader=fail_if_called,
        )

    with pytest.raises(HistoricalNavError, match="broker export contains no security identities"):
        reconstruct_historical_nav(
            export_path=gbp_csv,
            account={
                **account,
                "positions": [{"ticker": "AAA", "isin": "US0000000001", "quantity": 1.0}],
            },
            history_loader=fail_if_called,
        )


def test_gbp_holding_path_keeps_main_gbpusd_handling_without_extra_zero_check(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "gbp-holding.csv"
    csv_path.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Currency (Price / share),Exchange rate,Total,Currency (Total),"
        "Currency conversion fee,Result\n"
        "Deposit,2026-11-03 10:00:00,,,,DEP-1,,,,,100.00,GBP,0,\n"
        "Market buy,2026-11-04 10:00:00,US0000000001,AAA,Alpha,BUY-1,1,80.00,GBP,1,80.00,GBP,0,\n",
        encoding="utf-8",
    )
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 105.0,
        "cash_gbp": 20.0,
        "investments_value_gbp": 85.0,
        "positions": [
            {
                "ticker": "AAA",
                "isin": "US0000000001",
                "quantity": 1.0,
                "price_currency": "GBP",
            }
        ],
    }

    def loader(symbol: str, _start, _end) -> pd.DataFrame:
        dates = pd.to_datetime(["2026-11-03", "2026-11-04", "2026-11-05"])
        if symbol == "GBPUSD=X":
            return pd.DataFrame(
                {"Close": [0.0, 0.0, 0.0], "Stock Splits": [0.0, 0.0, 0.0]}, index=dates
            )
        if symbol in {"AAA.L", "AAA"}:
            return pd.DataFrame(
                {"Close": [80.0, 80.0, 85.0], "Stock Splits": [0.0, 0.0, 0.0]},
                index=dates,
            )
        return pd.DataFrame()

    result = reconstruct_historical_nav(
        export_path=csv_path,
        account=account,
        history_loader=loader,
    )
    assert result.performance_eligible is True
    assert result.cash_flows.verified is True


@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize(
    "bad_ccy", ["", "   ", "N/A", "NULL", "NaN", "None", "GBp", "GBX", "gbp", "USD"]
)
def test_cash_only_csv_total_currency_rejects_non_exact_literals_in_both_orders(
    tmp_path: Path, reverse_order: bool, bad_ccy: str
) -> None:
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
        "positions": [],
    }
    rows = [
        f"Deposit,2026-11-02 10:00:00,50.00,{bad_ccy},DEP-BAD\n",
        "Deposit,2026-11-03 10:00:00,50.00,GBP,DEP-GBP\n",
    ]
    if reverse_order:
        rows.reverse()
    csv_path = tmp_path / "cash-total-ccy.csv"
    csv_path.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n" + "".join(rows), encoding="utf-8"
    )

    with pytest.raises(HistoricalNavError) as exc_info:
        reconstruct_historical_nav(
            export_path=csv_path,
            account=account,
            history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("offline")),
        )
    assert exc_info.value.code == "account.nav_cash_only_foreign_currency_unsupported"


@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize(
    ("fee_col", "fee_ccy_col", "fee_val", "fee_ccy", "same_id"),
    [
        ("Deposit fee", "Currency (Deposit fee)", "1", "USD", False),
        ("Deposit fee", "Currency (Deposit fee)", "(1.00)", "EUR", False),
        ("Deposit fee", "Currency (Deposit fee)", "€1.00", "", False),
        ("Deposit fee", "Currency (Deposit fee)", "1", "USD", True),
        ("Deposit fee", "Currency (Deposit fee)", "1", "GBp", False),
        ("Deposit fee", "Currency (Deposit fee)", "1", "", False),
        ("Deposit fee", "Currency (Deposit fee)", "1", "N/A", False),
        ("Deposit fee", "Currency (Deposit fee)", "1", "NULL", False),
        ("Deposit fee", None, "1", None, False),
        ("Deposit fee", None, "1", None, True),
        ("Currency conversion fee", "Currency (Currency conversion fee)", "0.50", "EUR", False),
        ("Currency conversion fee", "Currency (Currency conversion fee)", "0.50", "", False),
        ("Currency conversion fee", None, "0.50", None, False),
        ("Withholding tax", "Currency (Withholding tax)", "0.25", "USD", False),
        ("Withholding tax", "Currency (Withholding tax)", "0.25", "USD", True),
    ],
)
def test_cash_only_csv_fee_currency_rejects_non_exact_literals_in_both_orders(
    tmp_path: Path,
    reverse_order: bool,
    fee_col: str,
    fee_ccy_col: str | None,
    fee_val: str,
    fee_ccy: str | None,
    same_id: bool,
) -> None:
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
        "positions": [],
    }
    second_id = "DEP-1" if same_id else "DEP-2"
    first_total = "100.00" if same_id else "50.00"
    second_total = "100.00" if same_id else "50.00"
    second_time = "2026-11-02 10:00:00" if same_id else "2026-11-03 10:00:00"
    if fee_ccy_col is None:
        header = f"Action,Time (UTC),Total,Currency (Total),ID,{fee_col}\n"
        rows = [
            f"Deposit,2026-11-02 10:00:00,{first_total},GBP,DEP-1,{fee_val}\n",
            f"Deposit,{second_time},{second_total},GBP,{second_id},0\n",
        ]
    else:
        header = f"Action,Time (UTC),Total,Currency (Total),ID,{fee_col},{fee_ccy_col}\n"
        rows = [
            f"Deposit,2026-11-02 10:00:00,{first_total},GBP,DEP-1,{fee_val},{fee_ccy}\n",
            f"Deposit,{second_time},{second_total},GBP,{second_id},1,GBP\n",
        ]
    if reverse_order:
        rows.reverse()
    csv_path = tmp_path / "cash-fee-ccy.csv"
    csv_path.write_text(header + "".join(rows), encoding="utf-8")

    with pytest.raises(HistoricalNavError) as exc_info:
        reconstruct_historical_nav(
            export_path=csv_path,
            account=account,
            history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("offline")),
        )
    assert exc_info.value.code == "account.nav_cash_only_foreign_currency_unsupported"


def test_cash_only_csv_gbp_fee_and_gbp_other_sidecar_still_succeed(tmp_path: Path) -> None:
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
        "positions": [],
    }
    csv_path = tmp_path / "cash-gbp-fee.csv"
    csv_path.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID,Deposit fee,Currency (Deposit fee)\n"
        "Deposit,2026-11-02 10:00:00,100.00,GBP,DEP-1,1.00,GBP\n",
        encoding="utf-8",
    )
    sidecar = tmp_path / "cash_transactions.json"
    sidecar.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "type": "OTHER",
                        "dateTime": "2026-11-02T10:00:00Z",
                        "amount": 5.0,
                        "currency": "GBP",
                        "reference": "OTH-1",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    result = reconstruct_historical_nav(
        export_path=csv_path,
        account=account,
        cash_transactions_path=sidecar,
        history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("offline")),
    )
    assert result.performance_eligible is True
    assert result.cash_flows.verified is True


@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("event_type", ["OTHER", "DEPOSIT", "DIVIDEND", ""])
@pytest.mark.parametrize("bad_ccy", ["USD", "GBp", "", None, "N/A", "NULL"])
def test_cash_only_sidecar_rejects_all_types_and_bad_currencies_in_both_orders(
    tmp_path: Path, reverse_order: bool, event_type: str, bad_ccy: str | None
) -> None:
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
        "positions": [],
    }
    csv_path = tmp_path / "gbp.csv"
    csv_path.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\nDeposit,2026-11-02 10:00:00,100.00,GBP,DEP\n",
        encoding="utf-8",
    )
    bad_item: dict[str, object] = {
        "type": event_type,
        "dateTime": "2026-11-02T10:00:00Z",
        "amount": 50.0,
        "reference": "DEP",
    }
    if bad_ccy is not None:
        bad_item["currency"] = bad_ccy
    gbp_item = {
        "type": "DEPOSIT",
        "dateTime": "2026-11-02T10:00:00Z",
        "amount": 100.0,
        "currency": "GBP",
        "reference": "DEP",
    }
    items = [gbp_item, bad_item] if reverse_order else [bad_item, gbp_item]
    sidecar = tmp_path / "cash_transactions.json"
    sidecar.write_text(json.dumps({"items": items}), encoding="utf-8")

    with pytest.raises(HistoricalNavError) as exc_info:
        reconstruct_historical_nav(
            export_path=csv_path,
            account=account,
            cash_transactions_path=sidecar,
            history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("offline")),
        )
    assert exc_info.value.code == "account.nav_cash_only_foreign_currency_unsupported"


def test_holding_account_skips_cash_only_raw_currency_guard(tmp_path: Path) -> None:
    csv_path = tmp_path / "holding-with-fee.csv"
    csv_path.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Currency (Price / share),Exchange rate,Total,Currency (Total),"
        "Currency conversion fee,Result,Deposit fee,Currency (Deposit fee)\n"
        "Deposit,2026-11-03 10:00:00,,,,DEP-1,,,,,100.00,GBP,0,,1.00,USD\n"
        "Market buy,2026-11-04 10:00:00,US0000000001,AAA,Alpha,BUY-1,1,80.00,GBP,1,80.00,GBP,0,,,\n",
        encoding="utf-8",
    )
    sidecar = tmp_path / "cash_transactions.json"
    sidecar.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "type": "OTHER",
                        "dateTime": "2026-11-03T10:00:00Z",
                        "amount": 50.0,
                        "currency": "USD",
                        "reference": "OTH-1",
                    },
                    {
                        "type": "DEPOSIT",
                        "dateTime": "2026-11-03T10:00:00Z",
                        "amount": 100.0,
                        "currency": "GBP",
                        "reference": "DEP-1",
                    },
                ],
                "reference_currencies": {"DEP-1": ["GBP", "USD"]},
            }
        ),
        encoding="utf-8",
    )
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 105.0,
        "cash_gbp": 20.0,
        "investments_value_gbp": 85.0,
        "positions": [
            {
                "ticker": "AAA",
                "isin": "US0000000001",
                "quantity": 1.0,
                "price_currency": "GBP",
            }
        ],
    }

    def loader(symbol: str, _start, _end) -> pd.DataFrame:
        dates = pd.to_datetime(["2026-11-03", "2026-11-04", "2026-11-05"])
        if symbol == "GBPUSD=X":
            return pd.DataFrame(
                {"Close": [1.25, 1.25, 1.25], "Stock Splits": [0.0, 0.0, 0.0]}, index=dates
            )
        if symbol in {"AAA.L", "AAA"}:
            return pd.DataFrame(
                {"Close": [80.0, 80.0, 85.0], "Stock Splits": [0.0, 0.0, 0.0]}, index=dates
            )
        return pd.DataFrame()

    result = reconstruct_historical_nav(
        export_path=csv_path,
        account=account,
        cash_transactions_path=sidecar,
        history_loader=loader,
    )
    assert result.performance_eligible is True
    assert result.cash_flows.verified is True


def test_cash_only_full_header_missing_total_currency_rejected_and_gbp_equivalent_succeeds(
    tmp_path: Path,
) -> None:
    from trading_max.application.errors import StageExecutionError
    from trading_max.application.nav_stages import AccountNavStage
    from trading_max.application.stages import StageContext
    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

    aud1_path = _export(tmp_path / "aud1-no-trades.csv")
    aud1_frame = pd.read_csv(aud1_path)
    aud1_deposits = aud1_frame.loc[aud1_frame["Action"] == "Deposit"]
    aud1_deposits.to_csv(aud1_path, index=False)
    account = {
        **_account(),
        "positions": [],
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
    }

    with pytest.raises(HistoricalNavError) as exc_info:
        reconstruct_historical_nav(
            export_path=aud1_path,
            account=account,
            history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected FX")),
        )
    assert exc_info.value.code == "account.nav_cash_only_foreign_currency_unsupported"

    state = tmp_path / "stage-missing-ccy"
    artifacts = ContentAddressedArtifactStore(state / "artifacts")
    stage = AccountNavStage(
        artifacts,
        SnapshotStore(state),
        history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected FX")),
    )
    stage._historical_export = lambda _profile: aud1_path
    ref = artifacts.put_json(key="account/invest.json", payload=account).ref
    selection = artifacts.put_json(
        key="account/selection.json", payload={"profiles": ["invest"]}
    ).ref
    with pytest.raises(StageExecutionError) as stage_exc:
        stage.run(
            StageContext(
                job_id="aud1-missing-ccy",
                scope="accounts",
                upstream_artifact_ids=(ref.artifact_id, selection.artifact_id),
            )
        )
    assert stage_exc.value.code == "account.nav_cash_only_foreign_currency_unsupported"

    gbp_path = tmp_path / "aud1-with-gbp.csv"
    explicit_gbp = aud1_deposits.copy()
    explicit_gbp["Currency (Total)"] = "GBP"
    explicit_gbp.to_csv(gbp_path, index=False)
    reconstructed = reconstruct_historical_nav(
        export_path=gbp_path,
        account=account,
        history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected FX")),
    )
    assert reconstructed.performance_eligible is True
    assert reconstructed.cash_flows.verified is True
    assert [event.amount_gbp for event in reconstructed.cash_flows.events] == [100.0]

    stage._historical_export = lambda _profile: gbp_path
    published = stage.run(
        StageContext(
            job_id="aud1-explicit-gbp",
            scope="accounts",
            upstream_artifact_ids=(ref.artifact_id, selection.artifact_id),
        )
    )
    assert [item.key for item in published.artifacts] == [
        "account/nav/daily_nav_a.csv",
        "account/nav/cash_flows_a.json",
        "account/nav/securities_a.json",
    ]


@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("full_header", [False, True])
@pytest.mark.parametrize("bad_ccy", ["USD", "GBp", "", "N/A", "NULL"])
def test_cash_only_same_id_conflicting_currency_returns_dedicated_error_in_both_orders(
    tmp_path: Path, reverse_order: bool, full_header: bool, bad_ccy: str
) -> None:
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
        "positions": [],
    }
    if full_header:
        header = (
            "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
            "Currency (Price / share),Exchange rate,Total,Currency (Total),"
            "Currency conversion fee,Result\n"
        )
        rows = [
            "Deposit,2026-11-02 10:00:00,,,,DEP,,,,,100.00,GBP,0,\n",
            f"Deposit,2026-11-02 10:00:00,,,,DEP,,,,,100.00,{bad_ccy},0,\n",
        ]
    else:
        header = "Action,Time (UTC),Total,Currency (Total),ID\n"
        rows = [
            "Deposit,2026-11-02 10:00:00,100.00,GBP,DEP\n",
            f"Deposit,2026-11-02 10:00:00,100.00,{bad_ccy},DEP\n",
        ]
    if reverse_order:
        rows.reverse()
    csv_path = tmp_path / "same-id-conflict.csv"
    csv_path.write_text(header + "".join(rows), encoding="utf-8")

    with pytest.raises(HistoricalNavError) as exc_info:
        reconstruct_historical_nav(
            export_path=csv_path,
            account=account,
            history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected FX")),
        )
    assert exc_info.value.code == "account.nav_cash_only_foreign_currency_unsupported"

    same_ccy_conflict = tmp_path / "same-id-same-ccy-conflict.csv"
    same_ccy_conflict.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n"
        "Deposit,2026-11-02 10:00:00,100.00,GBP,DEP\n"
        "Deposit,2026-11-02 10:00:00,200.00,GBP,DEP\n",
        encoding="utf-8",
    )
    with pytest.raises(HistoricalNavError) as same_ccy_exc:
        reconstruct_historical_nav(
            export_path=same_ccy_conflict,
            account=account,
            history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected FX")),
        )
    assert same_ccy_exc.value.code == "account.nav_reconstruction_failed"


def test_cash_only_ignores_empty_price_currency_and_non_monetary_text_columns(
    tmp_path: Path,
) -> None:
    account = {
        "fetched_at": "2026-11-05T16:00:00Z",
        "total_value_gbp": 100.0,
        "cash_gbp": 100.0,
        "investments_value_gbp": 0.0,
        "positions": [],
    }

    for stray_price_ccy in ("USD", "EUR"):
        empty_price_csv = tmp_path / f"empty-price-{stray_price_ccy}.csv"
        empty_price_csv.write_text(
            "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
            "Currency (Price / share),Exchange rate,Total,Currency (Total),"
            "Currency conversion fee,Result\n"
            f"Deposit,2026-11-02 10:00:00,,,,DEP-1,,,{stray_price_ccy},,100.00,GBP,0,\n",
            encoding="utf-8",
        )
        result = reconstruct_historical_nav(
            export_path=empty_price_csv,
            account=account,
            history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected FX")),
        )
        assert result.performance_eligible is True
        assert result.cash_flows.verified is True

    text_col_csv = tmp_path / "fee-description.csv"
    text_col_csv.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID,Fee description,Fee notes\n"
        "Deposit,2026-11-02 10:00:00,100.00,GBP,DEP-1,No fee,Waived\n",
        encoding="utf-8",
    )
    text_result = reconstruct_historical_nav(
        export_path=text_col_csv,
        account=account,
        history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected FX")),
    )
    assert text_result.performance_eligible is True
    assert text_result.cash_flows.verified is True

    nonzero_price_csv = tmp_path / "nonzero-price-usd.csv"
    nonzero_price_csv.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Currency (Price / share),Exchange rate,Total,Currency (Total),"
        "Currency conversion fee,Result\n"
        "Deposit,2026-11-02 10:00:00,,,,DEP-1,,10.00,USD,,100.00,GBP,0,\n",
        encoding="utf-8",
    )
    with pytest.raises(HistoricalNavError) as price_exc:
        reconstruct_historical_nav(
            export_path=nonzero_price_csv,
            account=account,
            history_loader=lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected FX")),
        )
    assert price_exc.value.code == "account.nav_cash_only_foreign_currency_unsupported"


def test_same_day_buy_cannot_source_an_earlier_sale(tmp_path: Path) -> None:
    path = _export(tmp_path / "ledger.csv")
    rows = pd.read_csv(path)
    sale = rows.iloc[[1]].assign(
        Action="Market sell", ID="sell", **{"Time (UTC)": "2026-01-05T14:00:00Z"}
    )
    purchase = rows.iloc[[1]].assign(ID="second-buy")
    pd.concat([rows, sale, purchase]).to_csv(path, index=False)
    result = reconstruct_historical_nav(
        export_path=path, account=_account(), history_loader=_history
    )
    assert not result.performance_eligible
    assert not result.cash_flows.verified
    assert all(
        row["PerformanceStatus"] == "unsourced_negative_position" and not row["TWRWealth"]
        for row in csv.DictReader(io.StringIO(result.content.decode()))
    )
    assert result.securities.days == []

    purchase["Time (UTC)"] = "2026-01-05T13:00:00Z"
    pd.concat([rows, sale, purchase]).to_csv(path, index=False)
    corrected = reconstruct_historical_nav(
        export_path=path, account=_account(), history_loader=_history, previous_nav=result.content
    )
    assert corrected.performance_eligible


@pytest.mark.parametrize("currency", ["USD", "EUR"])
@pytest.mark.parametrize("age", [7, 8])
@pytest.mark.parametrize("same_day", [2.0, 4.0])
def test_event_uses_last_completed_fx_with_calendar_age_limit(tmp_path, currency, age, same_day):
    export = _export(tmp_path / "fx.csv")
    rows = pd.read_csv(export)
    rows["Currency (Total)"] = currency
    rows.loc[1, ["Total", "Currency (Price / share)", "Exchange rate"]] = [100, currency, 1]
    rows.to_csv(export, index=False)
    prior = pd.Timestamp("2026-01-02") - pd.Timedelta(days=age)
    account = {**_account(), "cash_gbp": 0, "total_value_gbp": 60}
    account["positions"][0]["price_currency"] = currency

    def history(symbol, start, end):
        if symbol == f"GBP{currency}=X":
            days = pd.to_datetime([prior, "2026-01-01", "2026-01-02", "2026-01-05"])
            return pd.DataFrame({"Close": [1.25, 0.0, same_day, 2.0]}, index=days)
        return _history(symbol, start, end)

    result = reconstruct_historical_nav(export_path=export, account=account, history_loader=history)
    first = next(csv.DictReader(io.StringIO(result.content.decode())))
    assert first["ExternalFlowGBP"] == ("80.00000000" if age == 7 else "")
    assert first["CashGBP"] == f"{100 / same_day:.8f}"
    assert str(prior.date()) in first["FxEvidence"]
    assert result.performance_eligible is result.cash_flows.verified is (age == 7)


@pytest.mark.parametrize("future_rate", [3, 4])
def test_fx_gap_on_open_position_never_carries_converted_price_or_erases_prior_returns(
    tmp_path, future_rate
):
    export = _export(tmp_path / "ledger.csv")
    account = {**_account(), "fetched_at": "2026-01-16T20:00:00Z"}

    def history(symbol, start, end):
        if symbol == "GBPUSD=X":
            return pd.DataFrame(
                {"Close": [2, future_rate]}, index=pd.to_datetime(["2026-01-05", "2026-01-15"])
            )
        return _history(symbol, start, end)

    result = reconstruct_historical_nav(export_path=export, account=account, history_loader=history)
    rows = {r["Date"]: r for r in csv.DictReader(io.StringIO(result.content.decode()))}
    assert rows["2026-01-12"]["TWRWealth"] == "1.100000000000"
    assert rows["2026-01-13"]["SyntheticNAVGBP"] == ""
    assert rows["2026-01-13"]["DailyReturn"] == ""
    assert "USD FX stale" in rows["2026-01-13"]["FxEvidence"]
    assert float(rows["2026-01-15"]["SyntheticNAVGBP"]) == 50 + 120 / future_rate
    assert rows["2026-01-16"]["SyntheticNAVGBP"] == "110.00000000"
    assert rows["2026-01-16"]["TWRWealth"] == ""
    assert not result.performance_eligible
    assert result.securities.days == []


def test_foreign_flow_uses_proven_sterling_settlement_before_daily_fx(tmp_path):
    export = _export(tmp_path / "ledger.csv")
    rows = pd.read_csv(export)
    rows["Currency (Total)"] = "USD"
    rows.loc[0, ["Currency (Price / share)", "Exchange rate"]] = ["GBp", 80]
    rows.loc[1, ["Total", "Exchange rate"]] = [100, 1]
    rows.to_csv(export, index=False)
    account = {**_account(), "cash_gbp": 0, "total_value_gbp": 60}
    result = reconstruct_historical_nav(
        export_path=export, account=account, history_loader=_history
    )
    first = next(csv.DictReader(io.StringIO(result.content.decode())))
    assert result.performance_eligible
    assert first["ExternalFlowGBP"] == "80.00000000"
    assert "broker quote=2026-01-02" in first["FxEvidence"]
    assert result.cash_flows.events[0].amount_gbp == 80.0


def test_empty_fx_retains_prior_nav(tmp_path, monkeypatch):
    from trading_max.application.nav_stages import AccountNavStage
    from trading_max.application.stages import StageContext
    from trading_max.infrastructure import SnapshotStore

    store = SnapshotStore(tmp_path)
    artifacts = store.artifacts
    stage = AccountNavStage(artifacts, store, history_loader=_history)
    export = _export(tmp_path / "export.csv")
    monkeypatch.setattr(
        stage, "_historical_export", lambda profile: export if profile == "invest" else None
    )
    inputs = {f"account/{p}.json": _account() for p in ("invest", "isa")}
    inputs["account/broker_snapshot_metrics.json"] = {"accounts": dict.fromkeys("AB", _account())}
    refs = [artifacts.put_json(key=k, payload=v).ref for k, v in inputs.items()]
    context = StageContext(
        job_id="fx", scope="accounts", upstream_artifact_ids=tuple(r.artifact_id for r in refs)
    )
    previous = stage.run(context).artifacts
    store.publish(scope="accounts", source="fixture", artifacts=[*refs, *previous])
    stage.history_loader = lambda s, a, b: pd.DataFrame() if s == "GBPUSD=X" else _history(s, a, b)
    export.write_text(export.read_text() + "\n")
    current = {r.key: r for r in stage.run(context).artifacts}
    assert current["account/nav/daily_nav_a.csv"] in previous
    assert (
        artifacts.get_json(current["account/nav/status.json"].artifact_id).payload["A"]["status"]
        == "retained"
    )


def test_missing_trade_currency_and_empty_fx_never_price_dollars_as_pounds(tmp_path):
    export = _export(tmp_path / "ledger.csv")
    rows = pd.read_csv(export).drop(columns="Currency (Price / share)")
    rows.loc[1, ["Total", "Price / share"]] = [100, 13]
    rows.to_csv(export, index=False)

    def history(symbol, start, end):
        if symbol == "AAA":
            return pd.DataFrame({"Close": [13]}, index=pd.to_datetime(["2026-01-05"]))
        return pd.DataFrame()

    with pytest.raises(HistoricalNavError, match="GBPUSD history is unavailable"):
        reconstruct_historical_nav(export_path=export, account=_account(), history_loader=history)


def test_stale_held_close_uses_calendar_days_before_fx_fill_and_keeps_nav(tmp_path):
    export = _export(tmp_path / "ledger.csv")

    def replay(day, recovered=False):
        def history(symbol, start, end):
            if symbol == "GBPUSD=X":
                return pd.DataFrame(
                    {"Close": 2.0, "Stock Splits": 0.0}, index=pd.bdate_range(start, end)
                )
            frame = _history(symbol, start, end)
            if symbol == "AAA" and recovered:
                frame.loc[pd.Timestamp(end)] = [12.0, 0.0]
            return frame

        return reconstruct_historical_nav(
            export_path=export,
            account={**_account(), "fetched_at": f"2026-01-{day}T20:00:00Z"},
            history_loader=history,
        )

    assert replay(13).stale_prices == ()
    stale = replay(14)
    assert stale.stale_prices == ("stale_price:AAA:2026-01-06",)
    recovered = replay(14, recovered=True)
    assert recovered.stale_prices == ()
    assert stale.performance_eligible and stale.content == recovered.content


class _CashObservations:
    def __init__(self, marks, *, pie_cash=0.0):
        self.marks_raw = list(marks)
        self.marks = [
            BrokerSnapshotEvidence(
                fetched_at=pd.Timestamp(mark[0]),
                total=Decimal(str(mark[3] if len(mark) > 3 else mark[1] + mark[2])),
                available=Decimal(str(mark[1] - pie_cash)),
                reserved=Decimal("0"),
                in_pies=Decimal(str(pie_cash)),
                investments=Decimal(str(mark[2] + pie_cash)),
                kind="raw",
            )
            for mark in marks
        ]

    def local_observations(self, day, _observed_at):
        return [item for item in self.marks if item.fetched_at.date() == day]

    def prepare_fallback(self, _dates):
        return None

    def fallback_raw_observations(self, _day, _observed_at):
        return []

    fallback_metrics_observations = fallback_raw_observations


def _ledger_event(stamp, cash, *, external=False, withdrawal=False, currency="GBP"):
    return LedgerEvent(
        timestamp=pd.Timestamp(stamp),
        identity=None,
        quantity=0.0,
        currency=currency,
        cash=cash,
        external=external,
        withdrawal=withdrawal,
    )


PENDING_WITHDRAWAL = [
    _ledger_event("2026-01-02T08:00:00Z", 500.0, external=True),
    _ledger_event("2026-01-05T09:45:00Z", 1490.0),
    _ledger_event("2026-01-07T02:00:18Z", -1500.0, external=True, withdrawal=True),
    _ledger_event("2026-01-07T02:16:00Z", 0.2),
]


@pytest.mark.parametrize(
    ("marks", "expected"),
    [
        (
            [
                ("2026-01-05T09:40:01Z", 500.0, 23000.0),
                ("2026-01-05T09:50:01Z", 490.0, 21500.0),
                ("2026-01-06T23:50:00Z", 490.0, 21500.0),
            ],
            "2026-01-05T09:45:00Z",
        ),
        (
            [
                ("2026-01-05T09:50:01Z", 1990.0, 21500.0),
                ("2026-01-06T11:00:01Z", 1990.0, 21500.0),
                ("2026-01-06T11:10:01Z", 490.0, 21500.0),
            ],
            "2026-01-06T11:00:02Z",
        ),
        ([("2026-01-06T23:50:00Z", 490.0, 21500.0)], "2026-01-06T23:50:00Z"),
        ([("2026-01-06T23:50:00Z", 1990.0, 21500.0)], "2026-01-07T02:00:18Z"),
        ([("2026-01-06T23:50:00Z", 490.03, 21500.0)], "2026-01-07T02:00:18Z"),
        ([], "2026-01-07T02:00:18Z"),
    ],
    ids=[
        "with-sale",
        "cash-only",
        "no-earlier-mark",
        "not-deducted",
        "unexplained-gap",
        "no-marks",
    ],
)
def test_withdrawal_dates_from_broker_cash_deduction(marks, expected):
    dated = date_withdrawals_by_broker_cash(PENDING_WITHDRAWAL, _CashObservations(marks))
    assert [event.timestamp for event in dated if event.cash == -1500.0] == [pd.Timestamp(expected)]
    assert sum(event.cash for event in dated) == sum(event.cash for event in PENDING_WITHDRAWAL)
    assert [event.timestamp for event in dated] == sorted(event.timestamp for event in dated)


def test_withdrawals_keep_ledger_time_while_another_currency_holds_cash():
    marks = _CashObservations(
        [("2026-01-05T09:40:01Z", 500.0, 23000.0), ("2026-01-05T09:50:01Z", 490.0, 21500.0)]
    )
    card = [replace(event, withdrawal=False) for event in PENDING_WITHDRAWAL]
    dollars = [_ledger_event("2026-01-01T08:00:00Z", 100.0, currency="USD"), *PENDING_WITHDRAWAL]
    for events in (card, dollars):
        assert date_withdrawals_by_broker_cash(events, marks) == events
    converted = [
        _ledger_event("2026-01-01T08:00:00Z", 100.0, currency="USD"),
        _ledger_event("2026-01-03T08:00:00Z", -100.0, currency="USD"),
        *PENDING_WITHDRAWAL,
    ]
    dated = date_withdrawals_by_broker_cash(converted, marks)
    assert [event.timestamp for event in dated if event.cash == -1500.0] == [
        pd.Timestamp("2026-01-05T09:45:00Z")
    ]


def test_snapshot_whose_components_do_not_add_up_is_not_evidence():
    events = [
        _ledger_event("2026-01-02T08:00:00Z", 1000.0, external=True),
        _ledger_event("2026-01-07T02:00:00Z", -100.0, external=True, withdrawal=True),
    ]
    marks = _CashObservations([("2026-01-05T10:00:00Z", 1000.0, 1000.0, 1900.0)])
    assert date_withdrawals_by_broker_cash(events, marks) == events


def test_withdrawals_booked_in_reverse_order_are_both_redated():
    events = [
        _ledger_event("2026-01-02T08:00:00Z", 1000.0, external=True),
        _ledger_event("2026-01-07T02:00:00Z", -200.0, external=True, withdrawal=True),
        _ledger_event("2026-01-07T03:00:00Z", -100.0, external=True, withdrawal=True),
    ]
    marks = _CashObservations(
        [
            ("2026-01-05T10:00:00Z", 1000.0, 0.0),
            ("2026-01-05T11:00:00Z", 900.0, 0.0),
            ("2026-01-05T12:00:00Z", 700.0, 0.0),
        ]
    )
    dated = date_withdrawals_by_broker_cash(events, marks)
    assert [(event.timestamp, event.cash) for event in dated[1:]] == [
        (pd.Timestamp("2026-01-05T10:00:01Z"), -100.0),
        (pd.Timestamp("2026-01-05T11:00:01Z"), -200.0),
    ]


def test_a_withdrawal_matching_two_earlier_deductions_waits_for_them():
    events = [
        _ledger_event("2026-01-05T08:00:00Z", 1000.0, external=True),
        _ledger_event("2026-01-09T01:00:00Z", -300.0, external=True, withdrawal=True),
        _ledger_event("2026-01-09T02:00:00Z", -200.0, external=True, withdrawal=True),
        _ledger_event("2026-01-09T03:00:00Z", -100.0, external=True, withdrawal=True),
    ]
    marks = _CashObservations(
        [
            ("2026-01-05T20:00:00Z", 1000.0, 0.0),
            ("2026-01-06T20:00:00Z", 900.0, 0.0),
            ("2026-01-07T20:00:00Z", 700.0, 0.0),
            ("2026-01-08T20:00:00Z", 400.0, 0.0),
        ]
    )
    dated = date_withdrawals_by_broker_cash(events, marks)
    assert [(event.timestamp, event.cash) for event in dated[1:]] == [
        (pd.Timestamp("2026-01-05T20:00:01Z"), -100.0),
        (pd.Timestamp("2026-01-06T20:00:01Z"), -200.0),
        (pd.Timestamp("2026-01-07T20:00:01Z"), -300.0),
    ]


def test_snapshot_rounding_within_its_total_keeps_the_broker_cash():
    events = [
        _ledger_event("2026-01-02T08:00:00Z", 50.0, external=True),
        _ledger_event("2026-01-07T02:00:00Z", -30.0, external=True, withdrawal=True),
    ]
    held = ("2026-01-05T20:00:00Z", 50.0, 50.0, 100.0)
    for marks in (
        [held, ("2026-01-06T20:00:00Z", 20.03, 50.0, 70.0)],
        [
            held,
            ("2026-01-06T10:00:00Z", 20.0, 50.0, 70.03),
            ("2026-01-06T10:10:00Z", 20.0, 50.0, 70.0),
        ],
    ):
        dated = date_withdrawals_by_broker_cash(events, _CashObservations(marks))
        assert dated[-1].timestamp == pd.Timestamp("2026-01-05T20:00:01Z")


def _broker_account(stamp, cash, invested=21500.0):
    return {
        "fetched_at": stamp,
        "cash_gbp": cash,
        "investments_value_gbp": invested,
        "total_value_gbp": cash + invested,
    }


@pytest.mark.parametrize(
    ("marks", "cash", "expected"),
    [
        (
            [("2026-01-05T09:40:01Z", 500.0, 23000.0), ("2026-01-05T09:50:01Z", 490.0, 21500.0)],
            490.0,
            [("2026-01-05T09:45:00Z", -1500.0)],
        ),
        ([("2026-01-05T09:50:01Z", 490.0, 21500.0)], 490.0, []),
        (
            [("2026-01-05T09:40:01Z", 500.0, 23000.0), ("2026-01-05T09:50:01Z", 1985.0, 21500.0)],
            1985.0,
            [],
        ),
        (
            [("2026-01-05T09:40:01Z", 500.0, 23000.0), ("2026-01-05T09:50:01Z", 2490.0, 21500.0)],
            2490.0,
            [],
        ),
    ],
    ids=["deducted", "no-mark-before-deduction", "within-tolerance", "cash-added"],
)
def test_shortfall_awaiting_its_ledger_row_is_booked_where_cash_dropped(marks, cash, expected):
    events = PENDING_WITHDRAWAL[:2]
    dated = date_withdrawals_by_broker_cash(
        events, _CashObservations(marks), _broker_account("2026-01-06T23:50:00Z", cash)
    )
    added = [(event.timestamp, event.cash) for event in dated if event not in events]
    assert added == [(pd.Timestamp(stamp), amount) for stamp, amount in expected]
    assert all(event.external for event in dated if event not in events)


def test_ledger_row_replaces_the_booked_shortfall_at_the_same_moment():
    marks = _CashObservations(
        [("2026-01-05T09:40:01Z", 500.0, 23000.0), ("2026-01-05T09:50:01Z", 490.0, 21500.0)]
    )
    dated = date_withdrawals_by_broker_cash(
        PENDING_WITHDRAWAL, marks, _broker_account("2026-01-07T03:00:00Z", 490.2)
    )
    assert len(dated) == len(PENDING_WITHDRAWAL)
    assert [event.timestamp for event in dated if event.cash == -1500.0] == [
        pd.Timestamp("2026-01-05T09:45:00Z")
    ]


def test_shortfalls_from_separate_deductions_are_not_merged():
    deposit = _ledger_event("2026-01-05T08:00:00Z", 1000.0, external=True)
    first = _ledger_event("2026-01-08T02:00:00Z", -200.0, external=True, withdrawal=True)
    second = _ledger_event("2026-01-09T02:00:00Z", -100.0, external=True, withdrawal=True)
    marks = _CashObservations(
        [
            ("2026-01-05T20:00:00Z", 1000.0, 0.0),
            ("2026-01-06T20:00:00Z", 900.0, 0.0),
            ("2026-01-07T20:00:00Z", 700.0, 0.0),
            ("2026-01-08T20:00:00Z", 700.0, 0.0),
            ("2026-01-09T20:00:00Z", 700.0, 0.0),
        ]
    )

    def dated(day, cash, *events):
        available = _CashObservations(
            [mark for mark in marks.marks_raw if mark[0] <= f"{day}T20:00:00Z"]
        )
        return [
            (event.timestamp, event.cash)
            for event in date_withdrawals_by_broker_cash(
                [deposit, *events], available, _broker_account(f"{day}T20:00:00Z", cash, 0.0)
            )[1:]
        ]

    assert dated("2026-01-06", 900.0) == [(pd.Timestamp("2026-01-05T20:00:01Z"), -100.0)]
    assert dated("2026-01-07", 700.0) == []
    assert dated("2026-01-08", 700.0, first) == [(first.timestamp, -200.0)]
    assert dated("2026-01-09", 700.0, first, second) == [
        (pd.Timestamp("2026-01-05T20:00:01Z"), -100.0),
        (pd.Timestamp("2026-01-06T20:00:01Z"), -200.0),
    ]


def test_pending_withdrawal_books_no_loss_then_gain_across_days(tmp_path: Path) -> None:
    export = _export(tmp_path / "ledger.csv")

    def prices(symbol, _start, end):
        if symbol not in {"GBPUSD=X", "AAA"}:
            return pd.DataFrame()
        return pd.DataFrame(
            {"Close": 2.0 if symbol == "GBPUSD=X" else 10.0, "Stock Splits": 0.0},
            index=pd.bdate_range("2026-01-02", end),
        )

    def account(day, cash):
        return {
            **_account(),
            "fetched_at": f"{day}T20:00:00Z",
            "cash_gbp": cash,
            "investments_value_gbp": 50.0,
            "total_value_gbp": 50.0 + cash,
        }

    marks = None
    for day, cash in (("2026-01-06", 50.0), ("2026-01-07", 20.0), ("2026-01-08", 20.0)):
        marks = reconstruct_historical_nav(
            export_path=export,
            account=account(day, cash),
            history_loader=prices,
            previous_nav=marks,
        ).content
    ledger = pd.read_csv(export).fillna("").to_dict("records")
    ledger.append(
        {
            **ledger[0],
            "ID": "withdrawal-1",
            "Action": "Withdrawal",
            "Time (UTC)": "2026-01-09T02:00:00Z",
            "Total": -30.0,
        }
    )
    pd.DataFrame(ledger).to_csv(export, index=False)
    result = reconstruct_historical_nav(
        export_path=export,
        account=account("2026-01-09", 20.0),
        history_loader=prices,
        previous_nav=marks,
        broker_observations=_CashObservations(
            [
                ("2026-01-06T20:00:00Z", 50.0, 50.0),
                ("2026-01-07T20:00:00Z", 20.0, 50.0),
                ("2026-01-08T20:00:00Z", 20.0, 50.0),
            ]
        ),
    )
    rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(result.content.decode()))}
    assert result.performance_eligible
    assert [float(rows[f"2026-01-0{day}"]["ExternalFlowGBP"]) for day in (6, 7, 8, 9)] == [
        0.0,
        -30.0,
        0.0,
        0.0,
    ]
    assert [float(rows[f"2026-01-0{day}"]["DailyReturn"]) for day in (7, 8, 9)] == [0.0, 0.0, 0.0]
    assert result.cash_flows.events[-1].accounting_date.isoformat() == "2026-01-07"
    assert result.cash_flows.events[-1].amount_gbp == -30.0


@pytest.mark.parametrize("pie_cash", [0.0, 15.0], ids=["cash", "pie-cash-in-investments"])
def test_returns_continue_while_a_withdrawal_awaits_its_ledger_row(
    tmp_path: Path, pie_cash: float
) -> None:
    export = _export(tmp_path / "ledger.csv")

    def prices(symbol, _start, end):
        if symbol not in {"GBPUSD=X", "AAA"}:
            return pd.DataFrame()
        return pd.DataFrame(
            {"Close": 2.0 if symbol == "GBPUSD=X" else 10.0, "Stock Splits": 0.0},
            index=pd.bdate_range("2026-01-02", end),
        )

    marks = _CashObservations(
        [
            ("2026-01-06T20:00:00Z", 50.0, 50.0),
            ("2026-01-07T20:00:00Z", 20.0, 50.0),
            ("2026-01-08T20:00:00Z", 20.0, 50.0),
        ],
        pie_cash=pie_cash,
    )

    def run(day, cash, previous, **kwargs):
        return reconstruct_historical_nav(
            export_path=export,
            account={
                **_account(),
                "fetched_at": f"{day}T20:00:00Z",
                "cash_gbp": cash,
                "investments_value_gbp": 50.0,
                "total_value_gbp": 50.0 + cash,
            },
            history_loader=prices,
            previous_nav=previous,
            broker_observations=marks,
            **kwargs,
        )

    nav = run("2026-01-06", 50.0, None).content
    for day in ("2026-01-07", "2026-01-08"):
        result = run(day, 20.0, nav)
        nav = result.content
        assert result.performance_eligible
        assert [
            (flow.accounting_date.isoformat(), flow.amount_gbp) for flow in result.cash_flows.events
        ][-1] == ("2026-01-07", -30.0)
    rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(nav.decode()))}
    assert [float(rows[f"2026-01-0{day}"]["ExternalFlowGBP"]) for day in (7, 8)] == [-30.0, 0.0]
    assert [float(rows[f"2026-01-0{day}"]["DailyReturn"]) for day in (7, 8)] == [0.0, 0.0]

    sidecar = tmp_path / "cash_transactions.json"
    sidecar.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "type": "WITHDRAW",
                        "amount": -30.0,
                        "currency": "GBP",
                        "reference": "withdrawal-1",
                        "dateTime": "2026-01-09T02:00:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    paid = run("2026-01-09", 20.0, nav, cash_transactions_path=sidecar)
    assert paid.performance_eligible
    assert [(flow.occurred_at.isoformat(), flow.amount_gbp) for flow in paid.cash_flows.events][
        -1
    ] == (result.cash_flows.events[-1].occurred_at.isoformat(), -30.0)
    assert sum(flow.amount_gbp == -30.0 for flow in paid.cash_flows.events) == 1
