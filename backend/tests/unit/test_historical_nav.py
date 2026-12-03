from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pandas as pd
import pytest
from trading_max.analytics.historical_nav import (
    HistoricalListingCache,
    HistoricalNavError,
    _candidate_symbols,
    _resolve_price_series,
    reconstruct_historical_nav,
)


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
    assert not calls  # Changing prices alone must not reload all historical prices.
    assert all(flow["covered_until"] == marked["fetched_at"] for flow in advanced)
    assert [flow["events"] for flow in advanced] == [flow["events"] for flow in initial]

    # A changed cash balance at the same timestamp is not a mark-only refresh.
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

    # With matching 1.31.1 snapshot provenance (inPies excluded from totalValue),
    # replay removes the double-counted pie cash.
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

    # An older CSV has no intraday timestamp. Weekend ordering is still known,
    # but a Friday flow cannot be placed around Friday's retained native mark.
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

    symbol, prices = _resolve_price_series(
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

    symbol, prices = _resolve_price_series(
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

    symbol, prices = _resolve_price_series(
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


def test_closed_position_market_history_stops_after_final_trade(tmp_path: Path) -> None:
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
    days = pd.bdate_range("2026-01-02", "2026-01-12")
    requested_ends = []

    def history(symbol: str, _start, end) -> pd.DataFrame:
        if symbol == "GBPUSD=X":
            return pd.DataFrame(
                {"Close": 2.0, "Stock Splits": 0.0},
                index=days,
            )
        if symbol == "CLOSED":
            requested_ends.append(end)
            if end != pd.Timestamp("2026-01-06").date():
                return pd.DataFrame()
            return pd.DataFrame(
                {
                    "Close": [10.0, 12.0],
                    "Stock Splits": [0.0, 0.0],
                },
                index=pd.to_datetime(["2026-01-05", "2026-01-06"]),
            )
        return pd.DataFrame()

    result = reconstruct_historical_nav(
        export_path=export_path,
        account={
            "fetched_at": "2026-01-12T20:00:00Z",
            "total_value_gbp": 110.0,
            "cash_gbp": 110.0,
            "investments_value_gbp": 0.0,
            "positions": [],
        },
        history_loader=history,
    )

    assert result.symbols == {"isin:US0000000002": "CLOSED"}
    assert requested_ends == [pd.Timestamp("2026-01-06").date()]


def test_closed_position_retries_full_window_for_later_forward_split(tmp_path: Path) -> None:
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

    def history(symbol: str, _start, end) -> pd.DataFrame:
        if symbol == "GBPUSD=X":
            return pd.DataFrame(
                {"Close": 1.0, "Stock Splits": 0.0},
                index=days,
            )
        if symbol == "FORWARD":
            requested_ends.append(end)
            if end == pd.Timestamp("2026-01-06").date():
                return pd.DataFrame(
                    {
                        "Close": [10.0, 12.0],
                        "Stock Splits": [0.0, 0.0],
                    },
                    index=pd.to_datetime(["2026-01-05", "2026-01-06"]),
                )
            return pd.DataFrame(
                {
                    "Close": [10.0, 12.0, 11.5],
                    "Stock Splits": [0.0, 0.0, 10.0],
                },
                index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-09"]),
            )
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
    assert requested_ends == [
        pd.Timestamp("2026-01-06").date(),
        pd.Timestamp("2026-01-12").date(),
    ]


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

    # Authoritative broker original beats coexisting v1.31.1 derived account metrics.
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

    # Conflicting peer raw originals preserve ambiguity protection and never fall back to metrics.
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

    # When no raw original is available, derived metrics still recovers a quantized row.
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
    # Exact 1.97.2 (nav-v6) output for 2026-01-06 when broker reported 50/60/110.03:
    # v6 overwrote SyntheticNAVGBP to cash + invested = 110.00000000 and omitted BrokerResidualGBP.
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

    # Once written by v7 with explicit BrokerResidualGBP, subsequent rebuilds need zero lookups.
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

    # Without matching evidence, v6-overwritten total remains unknown and unchanged.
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

    # Out-of-tolerance snapshot is never adopted to alter a legacy row.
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

    # Derived account metrics alone can also restore the overwritten total when raw is absent.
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

    # v6 replay rewrite (cash = total - invested -> 50.03/60/110.03) restores raw 50/60/110.03/+0.03,
    # whereas legacy 1.31.1 metrics alone never un-fix an already-repaired 50/63/113 row.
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

    # 1. Timestamp-less legacy row never alters retained amounts under any layout or single/pair set.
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

    # 2. Same-second conflicting originals across disk and archive preserve 110.00 identically
    #    in both flat and tiered lookups.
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

    # 3. Uniquely timestamped 20:00 row with duplicate identical copies of 110.03 (plus unrelated
    #    19:00 original) deduplicates by content identity and resolves to 110.03 / +0.03 / 0.02727%.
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
