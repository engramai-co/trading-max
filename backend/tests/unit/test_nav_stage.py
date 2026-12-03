from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pandas as pd
import pytest
from trading_max.application.errors import (
    PublicationCancelled,
    StageExecutionError,
    WorkerShutdown,
)
from trading_max.application.nav_stages import AccountIntradayNavStage, AccountNavStage
from trading_max.application.stages import StageContext
from trading_max.infrastructure import (
    ContentAddressedArtifactStore,
    SnapshotStore,
)
from trading_max.infrastructure.job_queue import QueueConflict


def test_one_point_legacy_nav_requires_reconstruction() -> None:
    one_point = b"Date,SyntheticNAVGBP,DailyReturn,TWRWealth\n2026-08-15,100,,\n"
    established = one_point + b"2026-08-16,101,0.01,1.01\n"

    assert AccountNavStage._needs_reconstruction(None)
    assert AccountNavStage._needs_reconstruction(one_point)
    assert not AccountNavStage._needs_reconstruction(established)


def test_ineligible_old_reconstruction_is_retried_after_adapter_upgrade() -> None:
    old = (
        b"Date,SyntheticNAVGBP,DailyReturn,TWRWealth,ValuationSource,PerformanceStatus\n"
        b"2026-08-14,100,,,synthetic_reconstruction,missing_dated_cash_events\n"
        b"2026-08-15,101,,,broker_native,missing_dated_cash_events\n"
    )
    eligible = old.replace(b"missing_dated_cash_events", b"eligible")

    assert AccountNavStage._needs_reconstruction(old)
    assert not AccountNavStage._needs_reconstruction(eligible)
    assert AccountNavStage._needs_reconstruction(eligible, producer_version="nav-v3")
    assert AccountNavStage._needs_reconstruction(eligible, producer_version="nav-v4")
    assert AccountNavStage._needs_reconstruction(eligible, producer_version="nav-v5")
    assert AccountNavStage._needs_reconstruction(eligible, producer_version="nav-v6")
    assert not AccountNavStage._needs_reconstruction(
        eligible, producer_version=AccountNavStage.version
    )


def test_account_nav_stage_appends_current_account_to_both_histories(
    tmp_path: Path,
) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    nav = (
        b"Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        b"WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown\n"
        b"2026-08-01,10,90,100,0,0,,,\n"
    )
    refs = [
        artifacts.put_bytes(
            key=f"account/nav/daily_nav_{code.lower()}.csv",
            content=nav,
            kind="nav_series",
            media_type="text/csv",
            producer_version="fixture",
        )
        for code in ("A", "B")
    ]
    SnapshotStore(tmp_path).publish(
        scope="accounts",
        source="fixture",
        artifacts=refs,
    )
    account_refs = []
    for profile in ("invest", "isa"):
        account = artifacts.put_json(
            key=f"account/{profile}.json",
            payload={
                "fetched_at": "2026-08-02T20:00:00Z",
                "total_value_gbp": 110,
                "cash_gbp": 12,
                "investments_value_gbp": 98,
                "positions": [],
            },
            kind="account",
            producer_version="fixture",
        )
        account_refs.append(account.ref.artifact_id)

    result = AccountNavStage(
        artifacts,
        SnapshotStore(tmp_path),
    ).run(
        StageContext(
            job_id="job",
            scope="accounts",
            upstream_artifact_ids=tuple(account_refs),
        )
    )

    assert len(result.artifacts) == 2
    for ref in result.artifacts:
        stored = artifacts.get_bytes(ref.artifact_id)
        assert "2026-08-02" in stored.path.read_text(encoding="utf-8")
        assert "0.00000000" in stored.path.read_text(encoding="utf-8")


def test_account_nav_stage_initializes_first_verified_broker_baseline(
    tmp_path: Path,
) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    accounts = []
    for profile in ("invest", "isa"):
        stored = artifacts.put_json(
            key=f"account/{profile}.json",
            payload={
                "fetched_at": "2026-08-02T20:00:00Z",
                "total_value_gbp": 110,
                "cash_gbp": 12,
                "investments_value_gbp": 98,
            },
            kind="account",
            producer_version="fixture",
        )
        accounts.append(stored.ref.artifact_id)

    result = AccountNavStage(artifacts, SnapshotStore(tmp_path)).run(
        StageContext(
            job_id="job",
            scope="accounts",
            upstream_artifact_ids=tuple(accounts),
        )
    )

    assert len(result.artifacts) == 2
    assert len(result.warnings) == 2
    for ref in result.artifacts:
        stored = artifacts.get_bytes(ref.artifact_id)
        text = stored.path.read_text(encoding="utf-8")
        assert "2026-08-02" in text
        assert ",110.00000000," in text
        assert ref.quality.status == "warning"
        assert ref.dependency_artifact_ids == [
            next(
                artifact_id
                for artifact_id in accounts
                if artifacts.get_ref(artifact_id).key.endswith(
                    "invest.json" if ref.key.endswith("_a.csv") else "isa.json"
                )
            )
        ]


def test_account_nav_stage_rejects_a_partial_existing_ledger(tmp_path: Path) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    nav = artifacts.put_bytes(
        key="account/nav/daily_nav_a.csv",
        content=b"Date,SyntheticNAVGBP\n2026-08-01,100\n",
        kind="nav_series",
        media_type="text/csv",
        producer_version="fixture",
    )
    snapshots = SnapshotStore(tmp_path)
    snapshots.publish(scope="accounts", source="fixture", artifacts=[nav])
    accounts = []
    for profile in ("invest", "isa"):
        stored = artifacts.put_json(
            key=f"account/{profile}.json",
            payload={
                "fetched_at": "2026-08-02T20:00:00Z",
                "total_value_gbp": 110,
                "cash_gbp": 12,
                "investments_value_gbp": 98,
            },
            kind="account",
            producer_version="fixture",
        )
        accounts.append(stored.ref.artifact_id)

    try:
        AccountNavStage(artifacts, snapshots).run(
            StageContext(
                job_id="job",
                scope="accounts",
                upstream_artifact_ids=tuple(accounts),
            )
        )
    except Exception as exc:
        assert getattr(exc, "code", None) == "account.nav_missing"
        assert "incomplete" in str(exc)
    else:
        raise AssertionError("a partial trusted NAV ledger should fail loudly")


def test_intraday_nav_stage_publishes_a_rolling_anchor_without_daily_nav(
    tmp_path: Path,
) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    daily = artifacts.put_bytes(
        key="account/nav/daily_nav_a.csv",
        content=b"Date,SyntheticNAVGBP\n2026-08-01,100\n",
        kind="nav_series",
        media_type="text/csv",
        producer_version="fixture",
    )
    SnapshotStore(tmp_path).publish(
        scope="accounts",
        source="fixture",
        artifacts=[daily],
    )
    account_refs = []
    for profile, value in (("invest", 110), ("isa", 210)):
        stored = artifacts.put_json(
            key=f"account/intraday/{profile}.json",
            payload={
                "fetched_at": "2026-08-02T20:00:01Z",
                "total_value_gbp": value,
                "cash_gbp": 12,
            },
            kind="account",
            producer_version="fixture",
        )
        account_refs.append(stored.ref.artifact_id)

    result = AccountIntradayNavStage(
        artifacts,
        SnapshotStore(tmp_path),
    ).run(
        StageContext(
            job_id="intraday-job",
            scope="intraday",
            trigger="intraday",
            upstream_artifact_ids=tuple(account_refs),
        )
    )

    assert len(result.artifacts) == 1
    anchor = artifacts.get_json(result.artifacts[0].artifact_id).payload
    assert len(anchor["points"]) == 1
    assert anchor["points"][0]["total_value_gbp"] == 320
    assert anchor["points"][0]["flow_status"] == "unverified"


def test_three_intraday_publications_keep_history_and_previous_artifacts(
    tmp_path: Path,
) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    research = artifacts.put_json(
        key="research/technical.json",
        payload={"as_of": "2026-08-01", "rows": []},
        kind="technical",
        producer_version="fixture",
    )
    SnapshotStore(tmp_path).publish(
        scope="all",
        source="fixture",
        artifacts=[research],
    )
    snapshot_store = SnapshotStore(tmp_path)
    for index in range(3):
        account_refs = []
        timestamp = f"2026-08-02T20:{index * 10:02d}:01Z"
        for profile, value in (("invest", 110 + index), ("isa", 210 + index)):
            stored = artifacts.put_json(
                key=f"account/{profile}.json",
                payload={
                    "fetched_at": timestamp,
                    "total_value_gbp": value,
                    "cash_gbp": 12,
                },
                kind="account",
                producer_version="fixture",
            )
            account_refs.append(stored.ref)
        result = AccountIntradayNavStage(
            artifacts,
            snapshot_store,
        ).run(
            StageContext(
                job_id=f"intraday-{index}",
                scope="intraday",
                trigger="intraday",
                upstream_artifact_ids=tuple(ref.artifact_id for ref in account_refs),
            )
        )
        previous = snapshot_store.latest()
        assert previous is not None
        refs = {ref.key: ref for ref in previous.manifest.artifacts}
        refs.update({ref.key: ref for ref in account_refs})
        refs.update({ref.key: ref for ref in result.artifacts})
        snapshot_store.publish(
            scope="intraday",
            source="fixture",
            artifacts=list(refs.values()),
        )

    latest = snapshot_store.latest()
    assert latest is not None
    assert any(ref.key == "research/technical.json" for ref in latest.manifest.artifacts)
    anchor_ref = next(
        ref for ref in latest.manifest.artifacts if ref.key == "account/nav/valuation_history.json"
    )
    anchor = artifacts.get_json(anchor_ref.artifact_id).payload
    assert len(anchor["points"]) == 3


def _publish_values(artifacts, snapshots, key_pattern, times):
    refs = []
    for (profile, value), stamp in zip((("invest", 110), ("isa", 210)), times, strict=True):
        refs.append(
            artifacts.put_json(
                key=key_pattern.format(profile=profile),
                payload={"fetched_at": stamp, "total_value_gbp": value, "cash_gbp": 12},
                kind="account",
                producer_version="fixture",
            ).ref
        )
    return refs


@pytest.mark.parametrize(
    "times",
    [
        # Snapshots synced one after another, far apart after slow exports.
        ("2026-08-02T20:00:01Z", "2026-08-02T20:16:01Z"),
        # Snapshots older than the live points collected during the refresh.
        ("2026-08-02T19:40:01Z", "2026-08-02T19:40:05Z"),
    ],
)
def test_full_refresh_with_ill_timed_snapshots_keeps_history_without_a_point(
    tmp_path: Path, times: tuple[str, str]
) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path)
    stage = AccountIntradayNavStage(artifacts, snapshots)
    live = _publish_values(
        artifacts, snapshots, "account/intraday/{profile}.json", ("2026-08-02T20:00:01Z",) * 2
    )
    first = stage.run(
        StageContext(
            job_id="live",
            scope="intraday",
            trigger="intraday",
            upstream_artifact_ids=tuple(ref.artifact_id for ref in live),
        )
    )
    snapshots.publish(scope="intraday", source="fixture", artifacts=[*live, *first.artifacts])
    history = artifacts.get_json(first.artifacts[0].artifact_id).payload
    refreshed = _publish_values(artifacts, snapshots, "account/{profile}.json", times)

    result = stage.run(
        StageContext(
            job_id="refresh",
            scope="accounts",
            trigger="performance",
            upstream_artifact_ids=tuple(ref.artifact_id for ref in refreshed),
        )
    )

    published = artifacts.get_json(result.artifacts[0].artifact_id).payload
    assert published["points"] == history["points"]
    assert any("add no value point" in warning for warning in result.warnings)
    with pytest.raises(StageExecutionError, match=r"timestamp skew|older"):
        stage.run(
            StageContext(
                job_id="late-live",
                scope="intraday",
                trigger="intraday",
                upstream_artifact_ids=tuple(
                    ref.artifact_id
                    for ref in _publish_values(
                        artifacts, snapshots, "account/intraday/{profile}.json", times
                    )
                ),
            )
        )


def _sample_ledger(path: Path) -> Path:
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


def _sample_prices(symbol: str, _start, _end) -> pd.DataFrame:
    if symbol == "GBPUSD=X":
        return pd.DataFrame(
            {"Close": [2.0, 2.0, 2.0]},
            index=pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06"]),
        )
    if symbol == "AAA":
        return pd.DataFrame(
            {"Close": [10.0, 12.0]},
            index=pd.to_datetime(["2026-01-05", "2026-01-06"]),
        )
    return pd.DataFrame()


def test_account_nav_stage_append_and_rebuild_preserve_broker_total_and_residual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export = _sample_ledger(tmp_path / "ledger.csv")
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path)
    stage = AccountNavStage(artifacts, snapshots, history_loader=_sample_prices)
    monkeypatch.setattr(stage, "_historical_export", lambda _profile: export)

    def run_for(account_payload: dict) -> dict[str, str]:
        inputs = [
            artifacts.put_json(key=f"account/{profile}.json", payload=account_payload).ref
            for profile in ("invest", "isa")
        ]
        result = stage.run(
            StageContext(
                job_id="job",
                scope="accounts",
                upstream_artifact_ids=tuple(ref.artifact_id for ref in inputs),
            )
        )
        snapshots.publish(scope="accounts", source="fixture", artifacts=list(result.artifacts))
        ref = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_a.csv")
        return list(
            csv.DictReader(io.StringIO(artifacts.get_bytes(ref.artifact_id).path.read_text()))
        )[-1]

    base_account = {
        "fetched_at": "2026-01-06T12:00:00Z",
        "total_value_gbp": "110.00",
        "cash_gbp": "50.00",
        "investments_value_gbp": "60.00",
        "positions": [
            {"ticker": "AAA", "isin": "US0000000001", "quantity": 10.0, "price_currency": "USD"}
        ],
    }
    run_for(base_account)

    # Same-day mark-only append path: total advances to 110.03 with unchanged cash/positions.
    appended_last = run_for(
        {**base_account, "fetched_at": "2026-01-06T20:00:00Z", "total_value_gbp": "110.03"}
    )
    assert appended_last["SyntheticNAVGBP"] == "110.03000000"
    assert appended_last["BrokerResidualGBP"] == "0.03000000"

    # Force a rebuild of the exact same retained data by advancing producer_version requirement.
    latest = snapshots.latest()
    assert latest is not None
    stale_refs = [
        artifacts.put_bytes(
            key=ref.key,
            content=artifacts.get_bytes(ref.artifact_id).path.read_bytes(),
            kind=ref.kind,
            media_type=ref.media_type,
            producer_version="nav-v6",
        ).ref
        if ref.kind == "nav_series"
        else ref
        for ref in latest.manifest.artifacts
    ]
    snapshots.publish(scope="accounts", source="fixture", artifacts=stale_refs)
    rebuilt_last = run_for(
        {**base_account, "fetched_at": "2026-01-06T20:00:00Z", "total_value_gbp": "110.03"}
    )
    assert rebuilt_last["SyntheticNAVGBP"] == "110.03000000"
    assert rebuilt_last["CashGBP"] == "50.00000000"
    assert rebuilt_last["MarketValueGBP"] == "60.00000000"
    assert rebuilt_last["BrokerResidualGBP"] == "0.03000000"


def test_account_nav_stage_reports_every_failed_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_export = _sample_ledger(tmp_path / "good.csv")
    bad_export = tmp_path / "bad.csv"
    bad_export.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,Exchange rate,Total,Currency conversion fee\n",
        encoding="utf-8",
    )

    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path)
    stage = AccountNavStage(artifacts, snapshots, history_loader=_sample_prices)
    monkeypatch.setattr(
        stage,
        "_historical_export",
        lambda profile: bad_export if profile == "invest" else good_export,
    )
    account_refs = [
        artifacts.put_json(
            key=f"account/{profile}.json",
            payload={
                "fetched_at": "2026-01-06T20:00:00Z",
                "total_value_gbp": "110.00",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref.artifact_id
        for profile in ("invest", "isa")
    ]
    with pytest.raises(StageExecutionError, match=r"account A: .*no transactions") as exc_info:
        stage.run(
            StageContext(
                job_id="one-fails",
                scope="accounts",
                upstream_artifact_ids=tuple(account_refs),
            )
        )
    assert exc_info.value.code == "account.nav_reconstruction_failed"
    assert "account B" not in str(exc_info.value)

    monkeypatch.setattr(stage, "_historical_export", lambda _profile: bad_export)
    with pytest.raises(StageExecutionError, match=r"account A: .*account B: ") as both_failed:
        stage.run(
            StageContext(
                job_id="both-fail",
                scope="accounts",
                upstream_artifact_ids=tuple(account_refs),
            )
        )
    assert both_failed.value.code == "account.nav_reconstruction_failed"


def _range_prices(symbol: str, start, end) -> pd.DataFrame:
    dates = pd.bdate_range(start, end)
    if symbol == "GBPUSD=X":
        return pd.DataFrame({"Close": 2.0, "Stock Splits": 0.0}, index=dates)
    if symbol == "AAA":
        return pd.DataFrame({"Close": 12.0, "Stock Splits": 0.0}, index=dates)
    return pd.DataFrame()


def test_real_v6_migration_preserves_ordinary_rows_and_adjusts_only_proven_pie_rows(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    for profile in ("invest", "isa"):
        exports_dir = state_root / "trading212" / profile / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        export_path = _sample_ledger(exports_dir / "ledger.csv")
        (state_root / "trading212" / profile / "latest_export.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profile": profile,
                    "csv": {"path": str(export_path.relative_to(state_root / "trading212"))},
                }
            ),
            encoding="utf-8",
        )

    # Proven 1.31.1 Pie snapshot on invest for 2026-01-09 (totalValue omits inPies=0.03).
    invest_snaps = state_root / "trading212" / "invest" / "snapshots"
    invest_snaps.mkdir(parents=True, exist_ok=True)
    (invest_snaps / "snapshot_20260109T200000Z.json").write_text(
        json.dumps(
            {
                "fetched_at_utc": "2026-01-09T20:00:00Z",
                "account_summary": {
                    "currency": "GBP",
                    "totalValue": "113.00",
                    "cash": {
                        "availableToTrade": "50.00",
                        "reservedForOrders": "0",
                        "inPies": "0.03",
                    },
                    "investments": {"currentValue": "63.00"},
                },
            }
        ),
        encoding="utf-8",
    )
    # Ordinary snapshot on invest for 2026-01-07 (no pie cash; real +3p discrepancy).
    (invest_snaps / "snapshot_20260107T200000Z.json").write_text(
        json.dumps(
            {
                "fetched_at_utc": "2026-01-07T20:00:00Z",
                "account_summary": {
                    "currency": "GBP",
                    "totalValue": "110.03",
                    "cash": {"availableToTrade": "50.00"},
                    "investments": {"currentValue": "60.00"},
                },
            }
        ),
        encoding="utf-8",
    )

    # Real 1.97.2 (nav-v6) 12-column CSVs without BrokerResidualGBP.
    v6_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        "ValuationSource,ObservedAt,PerformanceStatus\n"
    )
    v6_invest = (
        v6_header
        + "2026-01-07,50.00000000,60.00000000,110.03000000,0.00000000,0.00000000,0.000000000000,1.000000000000,0.000000000000,broker_native,2026-01-07T20:00:00+00:00,eligible\n"
        + "2026-01-09,50.03000000,63.00000000,113.00000000,0.00000000,0.00000000,0.026992638371,1.026992638371,0.000000000000,broker_native,2026-01-09T20:00:00+00:00,eligible\n"
    ).encode()
    v6_isa = (
        v6_header
        + "2026-01-08,1.05000000,8.97000000,10.00000000,0.00000000,0.00000000,0.000000000000,1.000000000000,0.000000000000,broker_native,2026-01-08T20:00:00+00:00,eligible\n"
    ).encode()

    artifacts = ContentAddressedArtifactStore(state_root / "artifacts")
    snapshots = SnapshotStore(state_root)
    snapshots.publish(
        scope="accounts",
        source="v6-seed",
        artifacts=[
            artifacts.put_bytes(
                key="account/nav/daily_nav_a.csv",
                content=v6_invest,
                kind="nav_series",
                media_type="text/csv",
                producer_version="nav-v6",
            ).ref,
            artifacts.put_bytes(
                key="account/nav/daily_nav_b.csv",
                content=v6_isa,
                kind="nav_series",
                media_type="text/csv",
                producer_version="nav-v6",
            ).ref,
        ],
    )

    stage = AccountNavStage(
        artifacts, snapshots, state_root=state_root, history_loader=_range_prices
    )
    account_refs = [
        artifacts.put_json(
            key=f"account/{profile}.json",
            payload={
                "fetched_at": "2026-01-12T20:00:00Z",
                "total_value_gbp": "110.03",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref.artifact_id
        for profile in ("invest", "isa")
    ]
    result = stage.run(
        StageContext(
            job_id="v7-migrate",
            scope="accounts",
            upstream_artifact_ids=tuple(account_refs),
        )
    )
    ref_a = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_a.csv")
    ref_b = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_b.csv")
    rows_a = {
        row["Date"]: row
        for row in csv.DictReader(
            io.StringIO(artifacts.get_bytes(ref_a.artifact_id).path.read_text())
        )
    }
    rows_b = {
        row["Date"]: row
        for row in csv.DictReader(
            io.StringIO(artifacts.get_bytes(ref_b.artifact_id).path.read_text())
        )
    }

    # Historical ordinary v6 row keeps reported cash and real +0.03 residual.
    assert rows_a["2026-01-07"]["CashGBP"] == "50.00000000"
    assert rows_a["2026-01-07"]["MarketValueGBP"] == "60.00000000"
    assert rows_a["2026-01-07"]["SyntheticNAVGBP"] == "110.03000000"
    assert rows_a["2026-01-07"]["BrokerResidualGBP"] == "0.03000000"

    # Proven 1.31.1 Pie historical row adjusts cash from 50.03 -> 50.00 and residual -> 0.00.
    assert rows_a["2026-01-09"]["CashGBP"] == "50.00000000"
    assert rows_a["2026-01-09"]["MarketValueGBP"] == "63.00000000"
    assert rows_a["2026-01-09"]["SyntheticNAVGBP"] == "113.00000000"
    assert rows_a["2026-01-09"]["BrokerResidualGBP"] == "0.00000000"

    # Unprovenanced v6 negative-residual row keeps reported cash and negative residual.
    assert rows_b["2026-01-08"]["CashGBP"] == "1.05000000"
    assert rows_b["2026-01-08"]["MarketValueGBP"] == "8.97000000"
    assert rows_b["2026-01-08"]["SyntheticNAVGBP"] == "10.00000000"
    assert rows_b["2026-01-08"]["BrokerResidualGBP"] == "-0.02000000"

    # New terminal date also preserves broker total and residual.
    assert rows_a["2026-01-12"]["SyntheticNAVGBP"] == "110.03000000"
    assert rows_a["2026-01-12"]["BrokerResidualGBP"] == "0.03000000"


def test_account_nav_stage_high_precision_append_and_cross_day_rebuild_closed_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trading_max.analytics.accounts import account_snapshot_metrics
    from trading_max.ingestion.brokers.trading212 import snapshot_from_payload

    export = _sample_ledger(tmp_path / "ledger.csv")
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path)
    stage = AccountNavStage(artifacts, snapshots, history_loader=_range_prices)
    monkeypatch.setattr(stage, "_historical_export", lambda _profile: export)

    def run_for(account_payload: dict) -> dict[str, dict[str, str]]:
        inputs = [
            artifacts.put_json(key=f"account/{profile}.json", payload=account_payload).ref
            for profile in ("invest", "isa")
        ]
        result = stage.run(
            StageContext(
                job_id="job",
                scope="accounts",
                upstream_artifact_ids=tuple(ref.artifact_id for ref in inputs),
            )
        )
        snapshots.publish(scope="accounts", source="fixture", artifacts=list(result.artifacts))
        ref = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_a.csv")
        return {
            row["Date"]: row
            for row in csv.DictReader(
                io.StringIO(artifacts.get_bytes(ref.artifact_id).path.read_text())
            )
        }

    base = {
        "fetched_at": "2026-01-06T12:00:00Z",
        "total_value_gbp": "110.00",
        "cash_gbp": "50.00",
        "investments_value_gbp": "60.00",
        "positions": [
            {"ticker": "AAA", "isin": "US0000000001", "quantity": 10.0, "price_currency": "USD"}
        ],
    }
    run_for(base)

    raw_payload = {
        "fetched_at": "2026-01-06T20:00:00Z",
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
    snap = snapshot_from_payload("invest", "live", raw_payload)
    metrics_payload = account_snapshot_metrics("invest", snap).model_dump(
        mode="json", by_alias=False
    )
    # Mark-only same-day append path writes lossless high-precision Decimal cells.
    appended = run_for(metrics_payload)
    assert appended["2026-01-06"]["CashGBP"] == "40.050012006"
    assert appended["2026-01-06"]["SyntheticNAVGBP"] == "100.00001200"
    assert appended["2026-01-06"]["BrokerResidualGBP"] == "-0.050000006"

    # Cross-day rebuild (missing business day 2026-01-07 -> 2026-01-08) replays 2026-01-06 cleanly.
    rebuilt_cross_day = run_for({**base, "fetched_at": "2026-01-08T20:00:00Z"})
    assert rebuilt_cross_day["2026-01-06"]["CashGBP"] == "40.050012006"
    assert rebuilt_cross_day["2026-01-06"]["BrokerResidualGBP"] == "-0.050000006"

    # Force second rebuild via nav-v6 version mismatch.
    latest = snapshots.latest()
    assert latest is not None
    stale_refs = [
        artifacts.put_bytes(
            key=ref.key,
            content=artifacts.get_bytes(ref.artifact_id).path.read_bytes(),
            kind=ref.kind,
            media_type=ref.media_type,
            producer_version="nav-v6",
        ).ref
        if ref.kind == "nav_series"
        else ref
        for ref in latest.manifest.artifacts
    ]
    snapshots.publish(scope="accounts", source="fixture", artifacts=stale_refs)
    rebuilt_again = run_for({**base, "fetched_at": "2026-01-08T20:00:00Z"})
    assert rebuilt_again["2026-01-06"]["CashGBP"] == "40.050012006"
    assert rebuilt_again["2026-01-06"]["BrokerResidualGBP"] == "-0.050000006"


def test_account_nav_stage_attempts_second_account_on_missing_export_and_fx_timeout(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    for profile in ("invest", "isa"):
        profile_dir = state_root / "trading212" / profile
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "latest_export.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profile": profile,
                    "csv": {"path": f"{profile}/exports/missing.csv"},
                }
            ),
            encoding="utf-8",
        )

    artifacts = ContentAddressedArtifactStore(state_root / "artifacts")
    snapshots = SnapshotStore(state_root)
    account_refs = [
        artifacts.put_json(
            key=f"account/{profile}.json",
            payload={
                "fetched_at": "2026-01-06T20:00:00Z",
                "total_value_gbp": "110.00",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref.artifact_id
        for profile in ("invest", "isa")
    ]

    stage_missing = AccountNavStage(
        artifacts, snapshots, state_root=state_root, history_loader=_sample_prices
    )
    with pytest.raises(StageExecutionError, match=r"account A: .*account B: ") as missing_exc:
        stage_missing.run(
            StageContext(
                job_id="missing-export-csv",
                scope="accounts",
                upstream_artifact_ids=tuple(account_refs),
            )
        )
    assert missing_exc.value.code == "account.nav_reconstruction_failed"

    # Now restore valid exports for both accounts and inject a GBPUSD=X TimeoutError.
    for profile in ("invest", "isa"):
        exports_dir = state_root / "trading212" / profile / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        export_path = _sample_ledger(exports_dir / "ledger.csv")
        (state_root / "trading212" / profile / "latest_export.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profile": profile,
                    "csv": {"path": str(export_path.relative_to(state_root / "trading212"))},
                }
            ),
            encoding="utf-8",
        )

    fx_calls: list[str] = []

    def timeout_fx_loader(symbol: str, _start, _end) -> pd.DataFrame:
        fx_calls.append(symbol)
        if symbol == "GBPUSD=X":
            raise TimeoutError("yahoo fx timed out")
        return pd.DataFrame()

    stage_timeout = AccountNavStage(
        artifacts, snapshots, state_root=state_root, history_loader=timeout_fx_loader
    )
    with pytest.raises(StageExecutionError, match=r"account A: .*account B: ") as timeout_exc:
        stage_timeout.run(
            StageContext(
                job_id="fx-timeout",
                scope="accounts",
                upstream_artifact_ids=tuple(account_refs),
            )
        )
    assert timeout_exc.value.code == "account.nav_reconstruction_failed"
    assert len(fx_calls) == 2

    # Control/cancellation/queue errors must not be swallowed or converted to StageExecutionError.
    for control_exc in (
        WorkerShutdown("stop"),
        PublicationCancelled("cancel"),
        QueueConflict("lease lost"),
    ):

        def raise_control(_symbol: str, _start, _end, exc=control_exc) -> pd.DataFrame:
            raise exc

        stage_control = AccountNavStage(
            artifacts, snapshots, state_root=state_root, history_loader=raise_control
        )
        with pytest.raises(type(control_exc)):
            stage_control.run(
                StageContext(
                    job_id="control-error",
                    scope="accounts",
                    upstream_artifact_ids=tuple(account_refs),
                )
            )

    # Verify DurableWorker records account.nav_reconstruction_failed (never stage.unhandled)
    # and preserves WorkerShutdown release / PublicationCancelled cancellation semantics.
    from trading_max.application.stages import StageRegistry, StageResult
    from trading_max.domain import JobStatus
    from trading_max.infrastructure import SqliteDatabase, SqliteJobQueue
    from trading_max.worker import DurableWorker

    migrations = Path(__file__).resolve().parents[2] / "migrations"
    stored_account_refs = tuple(artifacts.get_ref(aid) for aid in account_refs)

    class _StubSnapshotStage:
        name = "accounts.snapshot"
        version = "stub-v1"
        required_for = frozenset({"accounts"})
        dependencies = ()

        def run(self, _context: StageContext) -> StageResult:
            return StageResult(artifacts=stored_account_refs)

    def run_worker_case(db_name: str, nav_stage: AccountNavStage):
        db = SqliteDatabase(tmp_path / db_name, migrations_dir=migrations)
        queue = SqliteJobQueue(db)
        try:
            job = queue.enqueue(
                "accounts",
                trigger="on_demand",
                stages=[
                    ("accounts.snapshot", "stub-v1"),
                    ("accounts.nav", AccountNavStage.version),
                ],
            )
            worker = DurableWorker(
                queue,
                StageRegistry([_StubSnapshotStage(), nav_stage]),
                worker_id=f"w-{db_name}",
            )
            try:
                ran = worker.run_once()
            finally:
                worker.close()
            return ran, queue.get(job.job_id)
        finally:
            db.close()

    ran_timeout, failed_record = run_worker_case("worker-timeout.db", stage_timeout)
    assert ran_timeout is True
    assert failed_record.status == JobStatus.FAILED
    assert failed_record.error_code == "account.nav_reconstruction_failed"
    assert "account A:" in (failed_record.error_message or "")
    assert "account B:" in (failed_record.error_message or "")

    def raise_shutdown(_symbol: str, _start, _end) -> pd.DataFrame:
        raise WorkerShutdown("stop")

    ran_shutdown, shutdown_record = run_worker_case(
        "worker-shutdown.db",
        AccountNavStage(artifacts, snapshots, state_root=state_root, history_loader=raise_shutdown),
    )
    assert ran_shutdown is True
    assert shutdown_record.status == JobStatus.QUEUED

    def raise_cancelled(_symbol: str, _start, _end) -> pd.DataFrame:
        raise PublicationCancelled("cancel")

    ran_cancel, cancel_record = run_worker_case(
        "worker-cancel.db",
        AccountNavStage(
            artifacts, snapshots, state_root=state_root, history_loader=raise_cancelled
        ),
    )
    assert ran_cancel is True
    assert cancel_record.status == JobStatus.INTERRUPTED


def test_v6_migration_prefers_broker_original_over_coexisting_legacy_metrics_and_restores_overwritten_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    state_root = tmp_path / "state"
    for profile in ("invest", "isa"):
        exports_dir = state_root / "trading212" / profile / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        export_path = _sample_ledger(exports_dir / "ledger.csv")
        (state_root / "trading212" / profile / "latest_export.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profile": profile,
                    "csv": {"path": str(export_path.relative_to(state_root / "trading212"))},
                }
            ),
            encoding="utf-8",
        )

    invest_snaps = state_root / "trading212" / "invest" / "snapshots"
    invest_snaps.mkdir(parents=True, exist_ok=True)
    # 2026-01-06 broker original (total 110.03) whose v6 reconstruction wrote 110.00.
    (invest_snaps / "snapshot_20260106T200000Z.json").write_text(
        json.dumps(
            {
                "fetched_at_utc": "2026-01-06T20:00:00Z",
                "account_summary": {
                    "currency": "GBP",
                    "totalValue": "110.03",
                    "cash": {"availableToTrade": "50.00", "reservedForOrders": "0", "inPies": "0"},
                    "investments": {"currentValue": "60.00"},
                },
            }
        ),
        encoding="utf-8",
    )
    # 2026-01-09 broker original on disk for v1.31.1 Pie row (inPies=0.03 omitted from totalValue).
    (invest_snaps / "snapshot_20260109T200000Z.json").write_text(
        json.dumps(
            {
                "fetched_at_utc": "2026-01-09T20:00:00Z",
                "account_summary": {
                    "currency": "GBP",
                    "totalValue": "113.00",
                    "cash": {
                        "availableToTrade": "50.00",
                        "reservedForOrders": "0",
                        "inPies": "0.03",
                    },
                    "investments": {"currentValue": "63.00"},
                },
            }
        ),
        encoding="utf-8",
    )

    artifacts = ContentAddressedArtifactStore(state_root / "artifacts")
    snapshots = SnapshotStore(state_root, artifacts=artifacts)

    # Coexisting legacy v1.31.1 account/invest.json (50.03/63/113) published on 2026-01-09.
    legacy_invest_metrics = artifacts.put_json(
        key="account/invest.json",
        as_of="2026-01-09",
        payload={
            "fetched_at": "2026-01-09T20:00:00Z",
            "total_value_gbp": "113.00",
            "cash_gbp": "50.03",
            "investments_value_gbp": "63.00",
        },
    ).ref
    snapshots.publish(
        scope="accounts",
        source="v1.31.1-invest",
        created_at=datetime(2026, 1, 9, 20, 0, tzinfo=UTC),
        artifacts=[legacy_invest_metrics],
    )

    # On ISA, NO on-disk snapshot exists for 2026-01-08: both raw/trading212/isa.json and legacy
    # v1.31.1 account/isa.json coexist inside the same SnapshotStore manifest.
    raw_isa_artifact = artifacts.put_json(
        key="raw/trading212/isa.json",
        as_of="2026-01-08",
        payload={
            "fetched_at": "2026-01-08T20:00:00Z",
            "account": {
                "total_value": "113.00",
                "cash_available": "50.00",
                "cash_reserved_for_orders": "0",
                "cash_in_pies": "0.03",
                "investments_value": "63.00",
            },
        },
    ).ref
    legacy_isa_metrics = artifacts.put_json(
        key="account/isa.json",
        as_of="2026-01-08",
        payload={
            "fetched_at": "2026-01-08T20:00:00Z",
            "total_value_gbp": "113.00",
            "cash_gbp": "50.03",
            "investments_value_gbp": "63.00",
        },
    ).ref
    snapshots.publish(
        scope="accounts",
        source="v1.31.1-isa",
        created_at=datetime(2026, 1, 8, 20, 0, tzinfo=UTC),
        artifacts=[raw_isa_artifact, legacy_isa_metrics],
    )

    v6_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        "ValuationSource,ObservedAt,PerformanceStatus\n"
    )
    v6_invest = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.100000000000,1.100000000000,0.000000000000,broker_native,2026-01-06T20:00:00+00:00,eligible\n"
        + "2026-01-07,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.000000000000,1.100000000000,0.000000000000,broker_native,2026-01-07T20:00:00+00:00,eligible\n"
        + "2026-01-09,50.03000000,63.00000000,113.00000000,0.00000000,0.00000000,0.027272727273,1.130000000000,0.000000000000,broker_native,2026-01-09T20:00:00+00:00,eligible\n"
    ).encode()
    v6_isa = (
        v6_header
        + "2026-01-08,50.03000000,63.00000000,113.00000000,0.00000000,0.00000000,0.000000000000,1.000000000000,0.000000000000,broker_native,2026-01-08T20:00:00+00:00,eligible\n"
    ).encode()
    snapshots.publish(
        scope="accounts",
        source="v6-seed",
        created_at=datetime(2026, 1, 9, 20, 1, tzinfo=UTC),
        artifacts=[
            artifacts.put_bytes(
                key="account/nav/daily_nav_a.csv",
                content=v6_invest,
                kind="nav_series",
                media_type="text/csv",
                producer_version="nav-v6",
            ).ref,
            artifacts.put_bytes(
                key="account/nav/daily_nav_b.csv",
                content=v6_isa,
                kind="nav_series",
                media_type="text/csv",
                producer_version="nav-v6",
            ).ref,
        ],
    )

    stage = AccountNavStage(
        artifacts, snapshots, state_root=state_root, history_loader=_range_prices
    )
    collect_calls = 0
    orig_collect = snapshots.collect_artifact_ids

    def spy_collect(*args, **kwargs):
        nonlocal collect_calls
        collect_calls += 1
        return orig_collect(*args, **kwargs)

    monkeypatch.setattr(snapshots, "collect_artifact_ids", spy_collect)
    monkeypatch.setattr(
        snapshots,
        "list",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("snapshots.list must not run")),
    )
    account_refs = [
        artifacts.put_json(
            key=f"account/{profile}.json",
            payload={
                "fetched_at": "2026-01-12T20:00:00Z",
                "total_value_gbp": "110.03",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref.artifact_id
        for profile in ("invest", "isa")
    ]
    result = stage.run(
        StageContext(
            job_id="v7-coexist-migrate",
            scope="accounts",
            upstream_artifact_ids=tuple(account_refs),
        )
    )
    ref_a = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_a.csv")
    ref_b = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_b.csv")
    rows_a = {
        row["Date"]: row
        for row in csv.DictReader(
            io.StringIO(artifacts.get_bytes(ref_a.artifact_id).path.read_text())
        )
    }
    rows_b = {
        row["Date"]: row
        for row in csv.DictReader(
            io.StringIO(artifacts.get_bytes(ref_b.artifact_id).path.read_text())
        )
    }

    # Both accounts needed fallback (invest 01-07, isa 01-08), yet manifests were streamed once total.
    assert collect_calls == 1

    # 2026-01-06 v6-overwritten 110.00 is restored to 110.03 with +0.03 residual.
    assert rows_a["2026-01-06"]["CashGBP"] == "50.00000000"
    assert rows_a["2026-01-06"]["MarketValueGBP"] == "60.00000000"
    assert rows_a["2026-01-06"]["SyntheticNAVGBP"] == "110.03000000"
    assert rows_a["2026-01-06"]["BrokerResidualGBP"] == "0.03000000"

    # 2026-01-07 has no evidence -> stays 110.00 / 0.00.
    assert rows_a["2026-01-07"]["SyntheticNAVGBP"] == "110.00000000"
    assert rows_a["2026-01-07"]["BrokerResidualGBP"] == "0.00000000"

    # 2026-01-09 on invest: on-disk broker original beats coexisting legacy account/invest.json.
    assert rows_a["2026-01-09"]["CashGBP"] == "50.00000000"
    assert rows_a["2026-01-09"]["MarketValueGBP"] == "63.00000000"
    assert rows_a["2026-01-09"]["SyntheticNAVGBP"] == "113.00000000"
    assert rows_a["2026-01-09"]["BrokerResidualGBP"] == "0.00000000"

    # 2026-01-08 on isa: SnapshotStore raw/trading212/isa.json beats coexisting account/isa.json.
    assert rows_b["2026-01-08"]["CashGBP"] == "50.00000000"
    assert rows_b["2026-01-08"]["MarketValueGBP"] == "63.00000000"
    assert rows_b["2026-01-08"]["SyntheticNAVGBP"] == "113.00000000"
    assert rows_b["2026-01-08"]["BrokerResidualGBP"] == "0.00000000"


def test_v6_migration_streams_manifests_lazily_and_deduplicates_artifact_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    state_root = tmp_path / "state"
    exports_dir = state_root / "trading212" / "invest" / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    export_path = _sample_ledger(exports_dir / "ledger.csv")
    (state_root / "trading212" / "invest" / "latest_export.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "invest",
                "csv": {"path": str(export_path.relative_to(state_root / "trading212"))},
            }
        ),
        encoding="utf-8",
    )

    artifacts = ContentAddressedArtifactStore(state_root / "artifacts")
    snapshots = SnapshotStore(state_root, artifacts=artifacts)

    # Seed 60 unrelated historical manifests with 80 unrelated refs each.
    filler_refs = [
        artifacts.put_json(key=f"research/item_{i}.json", payload={"i": i}, as_of="2025-11-01").ref
        for i in range(80)
    ]
    base_dt = datetime(2025, 11, 1, 12, 0, tzinfo=UTC)
    for idx in range(60):
        snapshots.publish(
            scope="research",
            source=f"filler-{idx}",
            created_at=base_dt + timedelta(hours=idx),
            artifacts=filler_refs,
        )

    # Publish 20 manifests all referencing the SAME raw + metrics artifacts for 2026-01-09,
    # plus 20 references to a metrics-only artifact for 2026-01-06 (v6-overwritten 110.00 -> 110.03).
    raw_0109 = artifacts.put_json(
        key="raw/trading212/invest.json",
        as_of="2026-01-09",
        payload={
            "fetched_at": "2026-01-09T20:00:00Z",
            "account": {
                "total_value": "113.00",
                "cash_available": "50.00",
                "cash_reserved_for_orders": "0",
                "cash_in_pies": "0.03",
                "investments_value": "63.00",
            },
        },
    ).ref
    metrics_0109 = artifacts.put_json(
        key="account/invest.json",
        as_of="2026-01-09",
        payload={
            "fetched_at": "2026-01-09T20:00:00Z",
            "total_value_gbp": "113.00",
            "cash_gbp": "50.03",
            "investments_value_gbp": "63.00",
        },
    ).ref
    metrics_0106 = artifacts.put_json(
        key="account/invest.json",
        as_of="2026-01-06",
        payload={
            "fetched_at": "2026-01-06T20:00:00Z",
            "total_value_gbp": "110.03",
            "cash_gbp": "50.00",
            "investments_value_gbp": "60.00",
        },
    ).ref
    for idx in range(20):
        snapshots.publish(
            scope="accounts",
            source=f"dup-{idx}",
            created_at=datetime(2026, 1, 9, 20, 0, tzinfo=UTC) + timedelta(minutes=idx),
            artifacts=[raw_0109, metrics_0109, metrics_0106],
        )

    v6_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        "ValuationSource,ObservedAt,PerformanceStatus\n"
    )
    v6_invest_unchanged = (
        v6_header
        + "2026-01-07,50.00000000,60.00000000,110.03000000,0.00000000,0.00000000,0.000000000000,1.000000000000,0.000000000000,broker_native,2026-01-07T20:00:00+00:00,eligible\n"
    ).encode()
    snapshots.publish(
        scope="accounts",
        source="v6-seed-unchanged-local",
        created_at=datetime(2026, 1, 9, 20, 45, tzinfo=UTC),
        artifacts=[
            artifacts.put_bytes(
                key="account/nav/daily_nav_a.csv",
                content=v6_invest_unchanged,
                kind="nav_series",
                media_type="text/csv",
                producer_version="nav-v6",
            ).ref
        ],
    )

    # Part 1a: When local on-disk raw snapshot confirms the retained row unchanged,
    # SnapshotStore manifests are NEVER scanned, and unrelated same-day intraday files are skipped.
    snaps_dir = state_root / "trading212" / "invest" / "snapshots"
    snaps_dir.mkdir(parents=True, exist_ok=True)
    local_0107 = snaps_dir / "snapshot_20260107T200000Z.json"
    local_0107.write_text(
        json.dumps(
            {
                "fetched_at_utc": "2026-01-07T20:00:00Z",
                "account_summary": {
                    "currency": "GBP",
                    "totalValue": "110.03",
                    "cash": {"availableToTrade": "50.00", "reservedForOrders": "0", "inPies": "0"},
                    "investments": {"currentValue": "60.00"},
                },
            }
        ),
        encoding="utf-8",
    )
    for minute in range(15):
        (snaps_dir / f"snapshot_20260107T10{minute:02d}00Z_live.json").write_text(
            "{}", encoding="utf-8"
        )
    local_0109 = snaps_dir / "snapshot_20260109T200000Z.json"
    local_0109.write_text(
        json.dumps(
            {
                "fetched_at_utc": "2026-01-09T20:00:00Z",
                "account_summary": {
                    "currency": "GBP",
                    "totalValue": "113.00",
                    "cash": {
                        "availableToTrade": "50.00",
                        "reservedForOrders": "0",
                        "inPies": "0.03",
                    },
                    "investments": {"currentValue": "63.00"},
                },
            }
        ),
        encoding="utf-8",
    )
    for minute in range(15):
        (snaps_dir / f"snapshot_20260109T10{minute:02d}00Z_live.json").write_text(
            "{}", encoding="utf-8"
        )

    read_snapshot_names: list[str] = []
    orig_read_text = Path.read_text

    def spy_read_text(self: Path, *args, **kwargs):
        if self.parent == snaps_dir:
            read_snapshot_names.append(self.name)
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)

    def forbid_list(*_args, **_kwargs):
        raise AssertionError("SnapshotStore.list must not be called during NAV migration")

    monkeypatch.setattr(snapshots, "list", forbid_list)
    collect_calls = 0
    orig_collect = snapshots.collect_artifact_ids

    def spy_collect(*args, **kwargs):
        nonlocal collect_calls
        collect_calls += 1
        return orig_collect(*args, **kwargs)

    monkeypatch.setattr(snapshots, "collect_artifact_ids", spy_collect)

    get_json_counts: dict[str, int] = {}
    orig_get_json = artifacts.get_json

    def spy_get_json(artifact_id: str):
        get_json_counts[artifact_id] = get_json_counts.get(artifact_id, 0) + 1
        return orig_get_json(artifact_id)

    monkeypatch.setattr(artifacts, "get_json", spy_get_json)

    selection_ref = artifacts.put_json(
        key="account/selection.json",
        payload={"profiles": ["invest"]},
    ).ref
    current_invest = artifacts.put_json(
        key="account/invest.json",
        payload={
            "fetched_at": "2026-01-12T20:00:00Z",
            "total_value_gbp": "110.03",
            "cash_gbp": "50.00",
            "investments_value_gbp": "60.00",
            "positions": [
                {
                    "ticker": "AAA",
                    "isin": "US0000000001",
                    "quantity": 10.0,
                    "price_currency": "USD",
                }
            ],
        },
    ).ref

    stage = AccountNavStage(
        artifacts, snapshots, state_root=state_root, history_loader=_range_prices
    )
    res_unchanged = stage.run(
        StageContext(
            job_id="local-unchanged",
            scope="accounts",
            upstream_artifact_ids=(selection_ref.artifact_id, current_invest.artifact_id),
        )
    )
    assert collect_calls == 0
    assert read_snapshot_names == ["snapshot_20260107T200000Z.json"]
    assert get_json_counts.get(raw_0109.artifact_id, 0) == 0
    assert get_json_counts.get(metrics_0109.artifact_id, 0) == 0
    ref_unchanged = next(
        ref for ref in res_unchanged.artifacts if ref.key == "account/nav/daily_nav_a.csv"
    )
    unchanged_rows = {
        row["Date"]: row
        for row in csv.DictReader(
            io.StringIO(artifacts.get_bytes(ref_unchanged.artifact_id).path.read_text())
        )
    }
    assert unchanged_rows["2026-01-07"]["SyntheticNAVGBP"] == "110.03000000"
    assert unchanged_rows["2026-01-07"]["BrokerResidualGBP"] == "0.03000000"

    # Part 1b: When local on-disk raw snapshot proposes modifying a retained amount (Pie 50.03 -> 50.00),
    # peer raw originals in manifests are verified via a single streaming pass with deduplicated reads,
    # unrelated intraday disk files are still skipped, and derived metrics are never read.
    v6_invest_local_modify = (
        v6_header
        + "2026-01-09,50.03000000,63.00000000,113.00000000,0.00000000,0.00000000,0.000000000000,1.000000000000,0.000000000000,broker_native,2026-01-09T20:00:00+00:00,eligible\n"
    ).encode()
    snapshots.publish(
        scope="accounts",
        source="v6-seed-local",
        created_at=datetime(2026, 1, 9, 21, 0, tzinfo=UTC),
        artifacts=[
            artifacts.put_bytes(
                key="account/nav/daily_nav_a.csv",
                content=v6_invest_local_modify,
                kind="nav_series",
                media_type="text/csv",
                producer_version="nav-v6",
            ).ref
        ],
    )
    read_snapshot_names.clear()
    get_json_counts.clear()
    res_local = stage.run(
        StageContext(
            job_id="local-modify",
            scope="accounts",
            upstream_artifact_ids=(selection_ref.artifact_id, current_invest.artifact_id),
        )
    )
    assert collect_calls == 1
    assert read_snapshot_names == ["snapshot_20260109T200000Z.json"]
    assert get_json_counts.get(raw_0109.artifact_id, 0) == 1
    assert get_json_counts.get(metrics_0109.artifact_id, 0) == 0
    ref_local = next(ref for ref in res_local.artifacts if ref.key == "account/nav/daily_nav_a.csv")
    local_rows = {
        row["Date"]: row
        for row in csv.DictReader(
            io.StringIO(artifacts.get_bytes(ref_local.artifact_id).path.read_text())
        )
    }
    assert local_rows["2026-01-09"]["CashGBP"] == "50.00000000"
    assert local_rows["2026-01-09"]["BrokerResidualGBP"] == "0.00000000"

    # Part 2: Remove local file and include both 2026-01-06 (metrics-only) and 2026-01-09 (raw+metrics).
    # Verify single streaming manifest pass, deduplicated single get_json per unique artifact, and
    # raw-over-metrics short-circuiting (metrics_0109 is never read because raw_0109 resolves 2026-01-09).
    local_0109.unlink()
    v6_invest_fallback = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.100000000000,1.100000000000,0.000000000000,broker_native,2026-01-06T20:00:00+00:00,eligible\n"
        + "2026-01-09,50.03000000,63.00000000,113.00000000,0.00000000,0.00000000,0.027272727273,1.130000000000,0.000000000000,broker_native,2026-01-09T20:00:00+00:00,eligible\n"
    ).encode()
    snapshots.publish(
        scope="accounts",
        source="v6-seed-fallback",
        created_at=datetime(2026, 1, 9, 22, 0, tzinfo=UTC),
        artifacts=[
            artifacts.put_bytes(
                key="account/nav/daily_nav_a.csv",
                content=v6_invest_fallback,
                kind="nav_series",
                media_type="text/csv",
                producer_version="nav-v6",
            ).ref
        ],
    )
    collect_calls = 0
    get_json_counts.clear()
    res_fallback = stage.run(
        StageContext(
            job_id="fallback-stream",
            scope="accounts",
            upstream_artifact_ids=(selection_ref.artifact_id, current_invest.artifact_id),
        )
    )
    assert collect_calls == 1
    assert get_json_counts.get(raw_0109.artifact_id, 0) == 1
    assert get_json_counts.get(metrics_0109.artifact_id, 0) == 0
    assert get_json_counts.get(metrics_0106.artifact_id, 0) == 1

    ref_fb = next(ref for ref in res_fallback.artifacts if ref.key == "account/nav/daily_nav_a.csv")
    fb_rows = {
        row["Date"]: row
        for row in csv.DictReader(
            io.StringIO(artifacts.get_bytes(ref_fb.artifact_id).path.read_text())
        )
    }
    assert fb_rows["2026-01-06"]["SyntheticNAVGBP"] == "110.03000000"
    assert fb_rows["2026-01-06"]["BrokerResidualGBP"] == "0.03000000"
    assert fb_rows["2026-01-09"]["CashGBP"] == "50.00000000"
    assert fb_rows["2026-01-09"]["BrokerResidualGBP"] == "0.00000000"


def test_v6_migration_storage_layout_and_duplicate_copies_are_invariant(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    v6_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        "ValuationSource,ObservedAt,PerformanceStatus\n"
    )

    def disk_raw_payload(
        ts: str, total: str, *, cash: str = "50.00", inv: str = "60.00", pies: str = "0"
    ) -> dict:
        return {
            "fetched_at_utc": ts,
            "account_summary": {
                "currency": "GBP",
                "totalValue": total,
                "cash": {
                    "availableToTrade": cash,
                    "reservedForOrders": "0",
                    "inPies": pies,
                },
                "investments": {"currentValue": inv},
            },
        }

    def archive_raw_payload(
        ts: str, total: str, *, cash: str = "50.00", inv: str = "60.00", pies: str = "0"
    ) -> dict:
        return {
            "fetched_at": ts,
            "account": {
                "total_value": total,
                "cash_available": cash,
                "cash_reserved_for_orders": "0",
                "cash_in_pies": pies,
                "investments_value": inv,
            },
        }

    def run_layout(
        name: str,
        *,
        v6_csv: bytes,
        disk_files: list[tuple[str, dict]],
        archive_entries: list[tuple[str, str, dict]],
    ) -> dict[str, dict[str, str]]:
        state_root = tmp_path / name
        exports_dir = state_root / "trading212" / "invest" / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        export_path = _sample_ledger(exports_dir / "ledger.csv")
        (state_root / "trading212" / "invest" / "latest_export.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profile": "invest",
                    "csv": {"path": str(export_path.relative_to(state_root / "trading212"))},
                }
            ),
            encoding="utf-8",
        )
        for rel_path, payload in disk_files:
            target = state_root / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(payload), encoding="utf-8")

        artifacts = ContentAddressedArtifactStore(state_root / "artifacts")
        snapshots = SnapshotStore(state_root, artifacts=artifacts)
        base_created = datetime(2026, 1, 6, 19, 0, tzinfo=UTC)
        for idx, (key, as_of, payload) in enumerate(archive_entries):
            ref = artifacts.put_json(key=key, as_of=as_of, payload=payload).ref
            snapshots.publish(
                scope="accounts",
                source=f"hist-{idx}",
                created_at=base_created + timedelta(minutes=idx),
                artifacts=[ref],
            )
        snapshots.publish(
            scope="accounts",
            source="v6-seed",
            created_at=datetime(2026, 1, 9, 21, 0, tzinfo=UTC),
            artifacts=[
                artifacts.put_bytes(
                    key="account/nav/daily_nav_a.csv",
                    content=v6_csv,
                    kind="nav_series",
                    media_type="text/csv",
                    producer_version="nav-v6",
                ).ref
            ],
        )
        selection_ref = artifacts.put_json(
            key="account/selection.json",
            payload={"profiles": ["invest"]},
        ).ref
        current_invest = artifacts.put_json(
            key="account/invest.json",
            payload={
                "fetched_at": "2026-01-12T20:00:00Z",
                "total_value_gbp": "110.03",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref
        stage = AccountNavStage(
            artifacts, snapshots, state_root=state_root, history_loader=_range_prices
        )
        result = stage.run(
            StageContext(
                job_id=f"job-{name}",
                scope="accounts",
                upstream_artifact_ids=(selection_ref.artifact_id, current_invest.artifact_id),
            )
        )
        nav_ref = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_a.csv")
        return {
            row["Date"]: row
            for row in csv.DictReader(
                io.StringIO(artifacts.get_bytes(nav_ref.artifact_id).path.read_text())
            )
        }

    # Case 1: Legacy v6 row WITHOUT ObservedAt (50/60/110.00) with the {19:00 -> 110.00, 20:00 -> 110.03}
    # pair placed on disk, in archive, split across tiers, with extra copies, or with only 20:00 present.
    # All layouts must agree on 110.00 / 0.00 / 0.000000000000 (eligible).
    v6_missing_obs = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.000000000000,1.100000000000,0.000000000000,broker_native,,eligible\n"
    ).encode()
    disk_1900 = (
        "trading212/invest/snapshots/snapshot_20260106T190000Z.json",
        disk_raw_payload("2026-01-06T19:00:00Z", "110.00"),
    )
    disk_2000 = (
        "trading212/invest/snapshots/snapshot_20260106T200000Z.json",
        disk_raw_payload("2026-01-06T20:00:00Z", "110.03"),
    )
    disk_1900_dup = (
        "raw/trading212/invest/snapshots/snapshot_20260106T190000Z_live.json",
        disk_raw_payload("2026-01-06T19:00:00Z", "110.00"),
    )
    disk_2000_dup = (
        "raw/trading212/invest/snapshots/snapshot_20260106T200000Z_live.json",
        disk_raw_payload("2026-01-06T20:00:00Z", "110.03"),
    )
    arch_1900 = (
        "raw/trading212/invest.json",
        "2026-01-06",
        archive_raw_payload("2026-01-06T19:00:00Z", "110.00"),
    )
    arch_2000 = (
        "raw/trading212/live/invest.json",
        "2026-01-06",
        archive_raw_payload("2026-01-06T20:00:00Z", "110.03"),
    )

    missing_obs_layouts = {
        "no_obs_both_disk": ([disk_1900, disk_2000], []),
        "no_obs_both_archive": ([], [arch_1900, arch_2000]),
        "no_obs_split_19_arch_20_disk": ([disk_2000], [arch_1900]),
        "no_obs_split_20_arch_19_disk": ([disk_1900], [arch_2000]),
        "no_obs_copied_both_and_dups": (
            [disk_1900, disk_2000, disk_1900_dup, disk_2000_dup],
            [arch_1900, arch_2000, arch_1900],
        ),
        "no_obs_only_20_disk": ([disk_2000], []),
    }
    for layout_name, (disk_files, archive_entries) in missing_obs_layouts.items():
        row = run_layout(
            layout_name,
            v6_csv=v6_missing_obs,
            disk_files=disk_files,
            archive_entries=archive_entries,
        )["2026-01-06"]
        assert row["SyntheticNAVGBP"] == "110.00000000", layout_name
        assert row["BrokerResidualGBP"] == "0.00000000", layout_name
        assert row["DailyReturn"] == "0.000000000000", layout_name
        assert row["PerformanceStatus"] == "eligible", layout_name

    # Case 2: Timestamped v6 row (ObservedAt=2026-01-06T20:00:00+00:00) with two conflicting
    # same-second originals (110.00 vs 110.03) across disk, archive, split tiers, and extra copies.
    # All layouts must merge peer raw originals and preserve 110.00 / 0.00 / 0.000000000000.
    v6_timestamped = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.000000000000,1.100000000000,0.000000000000,broker_native,2026-01-06T20:00:00+00:00,eligible\n"
    ).encode()
    disk_2000_conflict = (
        "trading212/invest/snapshots/snapshot_20260106T200000Z_live.json",
        disk_raw_payload("2026-01-06T20:00:00Z", "110.00"),
    )
    arch_2000_conflict = (
        "raw/trading212/invest.json",
        "2026-01-06",
        archive_raw_payload("2026-01-06T20:00:00Z", "110.00"),
    )

    same_second_conflict_layouts = {
        "conflict_both_disk": ([disk_2000, disk_2000_conflict], []),
        "conflict_both_archive": ([], [arch_2000, arch_2000_conflict]),
        "conflict_split_11003_disk_11000_arch": ([disk_2000], [arch_2000_conflict]),
        "conflict_split_11000_disk_11003_arch": ([disk_2000_conflict], [arch_2000]),
        "conflict_copied_both_and_dups": (
            [disk_2000, disk_2000_conflict, disk_2000_dup],
            [arch_2000, arch_2000_conflict, arch_2000],
        ),
    }
    for layout_name, (disk_files, archive_entries) in same_second_conflict_layouts.items():
        row = run_layout(
            layout_name,
            v6_csv=v6_timestamped,
            disk_files=disk_files,
            archive_entries=archive_entries,
        )["2026-01-06"]
        assert row["SyntheticNAVGBP"] == "110.00000000", layout_name
        assert row["BrokerResidualGBP"] == "0.00000000", layout_name
        assert row["DailyReturn"] == "0.000000000000", layout_name
        assert row["PerformanceStatus"] == "eligible", layout_name

    # Case 3: Uniquely provenanced timestamped rows (2026-01-06 v6-overwritten 110.00 -> 110.03
    # alongside unrelated 19:00 original, plus 2026-01-09 Pie 50.03 -> 50.00) remain identical
    # across disk, archive, split tiers, and extra duplicate identical copies — preserving
    # 110.03, +0.03 residual, and exact 0.02727% (0.000272727273) daily return.
    v6_proven = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.000000000000,1.100000000000,0.000000000000,broker_native,2026-01-06T20:00:00+00:00,eligible\n"
        + "2026-01-09,50.03000000,63.00000000,113.00000000,0.00000000,0.00000000,0.027272727273,1.130000000000,0.000000000000,broker_native,2026-01-09T20:00:00+00:00,eligible\n"
    ).encode()
    disk_pie = (
        "trading212/invest/snapshots/snapshot_20260109T200000Z.json",
        disk_raw_payload("2026-01-09T20:00:00Z", "113.00", cash="50.00", inv="63.00", pies="0.03"),
    )
    disk_pie_dup = (
        "raw/trading212/invest/snapshots/snapshot_20260109T200000Z_live.json",
        disk_raw_payload("2026-01-09T20:00:00Z", "113.00", cash="50.00", inv="63.00", pies="0.03"),
    )
    arch_pie = (
        "raw/trading212/invest.json",
        "2026-01-09",
        archive_raw_payload(
            "2026-01-09T20:00:00Z", "113.00", cash="50.00", inv="63.00", pies="0.03"
        ),
    )
    proven_layouts = {
        "proven_disk_only": ([disk_1900, disk_2000, disk_pie], []),
        "proven_archive_only": ([], [arch_1900, arch_2000, arch_pie]),
        "proven_split": ([disk_2000, disk_pie], [arch_1900]),
        "proven_extra_duplicate_copies": (
            [
                disk_1900,
                disk_2000,
                disk_2000_dup,
                ("trading212/invest/snapshots/snapshot_20260106T200000Z_live.json", disk_2000[1]),
                disk_pie,
                disk_pie_dup,
            ],
            [
                arch_1900,
                arch_2000,
                ("raw/trading212/invest.json", "2026-01-06", arch_2000[2]),
                arch_pie,
            ],
        ),
    }
    for layout_name, (disk_files, archive_entries) in proven_layouts.items():
        rows = run_layout(
            layout_name,
            v6_csv=v6_proven,
            disk_files=disk_files,
            archive_entries=archive_entries,
        )
        row_06 = rows["2026-01-06"]
        assert row_06["CashGBP"] == "50.00000000", layout_name
        assert row_06["MarketValueGBP"] == "60.00000000", layout_name
        assert row_06["SyntheticNAVGBP"] == "110.03000000", layout_name
        assert row_06["BrokerResidualGBP"] == "0.03000000", layout_name
        assert row_06["DailyReturn"] == "0.000272727273", layout_name
        assert row_06["PerformanceStatus"] == "eligible", layout_name

        row_09 = rows["2026-01-09"]
        assert row_09["CashGBP"] == "50.00000000", layout_name
        assert row_09["MarketValueGBP"] == "63.00000000", layout_name
        assert row_09["SyntheticNAVGBP"] == "113.00000000", layout_name
        assert row_09["BrokerResidualGBP"] == "0.00000000", layout_name
        assert row_09["PerformanceStatus"] == "eligible", layout_name


def test_v6_migration_archive_scan_permission_error_keeps_existing_value_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from trading_max.application.stages import StageRegistry, StageResult
    from trading_max.domain import JobStatus
    from trading_max.infrastructure import SqliteDatabase, SqliteJobQueue
    from trading_max.worker import DurableWorker

    v6_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        "ValuationSource,ObservedAt,PerformanceStatus\n"
    )
    v6_timestamped = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.000000000000,1.100000000000,0.000000000000,broker_native,2026-01-06T20:00:00+00:00,eligible\n"
    ).encode()

    def build_state(name: str, *, include_disk_conflict: bool, archive_total: str):
        state_root = tmp_path / name
        exports_dir = state_root / "trading212" / "invest" / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        export_path = _sample_ledger(exports_dir / "ledger.csv")
        (state_root / "trading212" / "invest" / "latest_export.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profile": "invest",
                    "csv": {"path": str(export_path.relative_to(state_root / "trading212"))},
                }
            ),
            encoding="utf-8",
        )
        if include_disk_conflict:
            snaps_dir = state_root / "trading212" / "invest" / "snapshots"
            snaps_dir.mkdir(parents=True, exist_ok=True)
            (snaps_dir / "snapshot_20260106T200000Z.json").write_text(
                json.dumps(
                    {
                        "fetched_at_utc": "2026-01-06T20:00:00Z",
                        "account_summary": {
                            "currency": "GBP",
                            "totalValue": "110.03",
                            "cash": {
                                "availableToTrade": "50.00",
                                "reservedForOrders": "0",
                                "inPies": "0",
                            },
                            "investments": {"currentValue": "60.00"},
                        },
                    }
                ),
                encoding="utf-8",
            )
        artifacts = ContentAddressedArtifactStore(state_root / "artifacts")
        snapshots = SnapshotStore(state_root, artifacts=artifacts)
        arch_ref = artifacts.put_json(
            key="raw/trading212/invest.json",
            as_of="2026-01-06",
            payload={
                "fetched_at": "2026-01-06T20:00:00Z",
                "account": {
                    "total_value": archive_total,
                    "cash_available": "50.00",
                    "cash_reserved_for_orders": "0",
                    "cash_in_pies": "0",
                    "investments_value": "60.00",
                },
            },
        ).ref
        snapshots.publish(
            scope="accounts",
            source="hist-0",
            created_at=datetime(2026, 1, 6, 20, 0, tzinfo=UTC),
            artifacts=[arch_ref],
        )
        v6_ref = artifacts.put_bytes(
            key="account/nav/daily_nav_a.csv",
            content=v6_timestamped,
            kind="nav_series",
            media_type="text/csv",
            producer_version="nav-v6",
        ).ref
        snapshots.publish(
            scope="accounts",
            source="v6-seed",
            created_at=datetime(2026, 1, 9, 21, 0, tzinfo=UTC),
            artifacts=[v6_ref],
        )
        selection_ref = artifacts.put_json(
            key="account/selection.json",
            payload={"profiles": ["invest"]},
        ).ref
        current_invest = artifacts.put_json(
            key="account/invest.json",
            payload={
                "fetched_at": "2026-01-12T20:00:00Z",
                "total_value_gbp": "110.03",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref
        return state_root, artifacts, snapshots, (selection_ref, current_invest)

    # 1. Reviewer counterexample: split same-second conflict (110.03 on disk, 110.00 in archive).
    # Fault-free baseline output.
    baseline_root, base_artifacts, base_snapshots, base_refs = build_state(
        "split-baseline", include_disk_conflict=True, archive_total="110.00"
    )
    base_stage = AccountNavStage(
        base_artifacts, base_snapshots, state_root=baseline_root, history_loader=_range_prices
    )
    base_res = base_stage.run(
        StageContext(
            job_id="split-baseline",
            scope="accounts",
            upstream_artifact_ids=tuple(ref.artifact_id for ref in base_refs),
        )
    )
    base_csv_bytes = base_artifacts.get_bytes(
        next(
            ref for ref in base_res.artifacts if ref.key == "account/nav/daily_nav_a.csv"
        ).artifact_id
    ).path.read_bytes()

    # Injected single PermissionError on archive scan keeps existing 110.00 v6 snapshot and reports account A.
    fault_root, fault_artifacts, fault_snapshots, fault_refs = build_state(
        "split-fault", include_disk_conflict=True, archive_total="110.00"
    )
    fault_stage = AccountNavStage(
        fault_artifacts, fault_snapshots, state_root=fault_root, history_loader=_range_prices
    )
    orig_collect = fault_snapshots.collect_artifact_ids
    scan_calls = 0

    def one_shot_permission_error(*args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        if scan_calls == 1:
            raise PermissionError("archive manifest directory unreadable")
        return orig_collect(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(fault_snapshots, "collect_artifact_ids", one_shot_permission_error)
        with pytest.raises(StageExecutionError, match=r"account A:") as exc_info:
            fault_stage.run(
                StageContext(
                    job_id="split-fail",
                    scope="accounts",
                    upstream_artifact_ids=tuple(ref.artifact_id for ref in fault_refs),
                )
            )
    assert exc_info.value.code == "account.nav_reconstruction_failed"
    assert scan_calls == 1

    latest_after_fail = fault_snapshots.latest()
    assert latest_after_fail is not None
    kept_ref = next(
        ref
        for ref in latest_after_fail.manifest.artifacts
        if ref.key == "account/nav/daily_nav_a.csv"
    )
    assert kept_ref.producer_version == "nav-v6"
    kept_rows = {
        row["Date"]: row
        for row in csv.DictReader(
            io.StringIO(fault_artifacts.get_bytes(kept_ref.artifact_id).path.read_text())
        )
    }
    assert kept_rows["2026-01-06"]["SyntheticNAVGBP"] == "110.00000000"

    # Next run without the fault recovers and matches the fault-free output byte-for-byte.
    recovered_res = fault_stage.run(
        StageContext(
            job_id="split-recover",
            scope="accounts",
            upstream_artifact_ids=tuple(ref.artifact_id for ref in fault_refs),
        )
    )
    recovered_csv_bytes = fault_artifacts.get_bytes(
        next(
            ref for ref in recovered_res.artifacts if ref.key == "account/nav/daily_nav_a.csv"
        ).artifact_id
    ).path.read_bytes()
    assert recovered_csv_bytes == base_csv_bytes
    recovered_row = {
        row["Date"]: row for row in csv.DictReader(io.StringIO(recovered_csv_bytes.decode()))
    }["2026-01-06"]
    assert recovered_row["SyntheticNAVGBP"] == "110.00000000"
    assert recovered_row["BrokerResidualGBP"] == "0.00000000"
    assert recovered_row["DailyReturn"] == "0.000000000000"
    assert recovered_row["PerformanceStatus"] == "eligible"

    # 2. Archive-only correction (v6 110.00, archive 110.03): fail-then-recover via DurableWorker
    # must NOT lock in 110.00 and must match fault-free 110.03 / +0.03 / 0.000272727273 on retry.
    arch_base_root, arch_base_artifacts, arch_base_snapshots, arch_base_refs = build_state(
        "arch-baseline", include_disk_conflict=False, archive_total="110.03"
    )
    arch_base_res = AccountNavStage(
        arch_base_artifacts,
        arch_base_snapshots,
        state_root=arch_base_root,
        history_loader=_range_prices,
    ).run(
        StageContext(
            job_id="arch-baseline",
            scope="accounts",
            upstream_artifact_ids=tuple(ref.artifact_id for ref in arch_base_refs),
        )
    )
    arch_base_bytes = arch_base_artifacts.get_bytes(
        next(
            ref for ref in arch_base_res.artifacts if ref.key == "account/nav/daily_nav_a.csv"
        ).artifact_id
    ).path.read_bytes()

    w_root, w_artifacts, w_snapshots, w_refs = build_state(
        "worker-recover", include_disk_conflict=False, archive_total="110.03"
    )
    migrations = Path(__file__).resolve().parents[2] / "migrations"
    db = SqliteDatabase(tmp_path / "worker-archive-fault.db", migrations_dir=migrations)
    queue = SqliteJobQueue(db)
    w_stage = AccountNavStage(
        w_artifacts, w_snapshots, state_root=w_root, history_loader=_range_prices
    )

    class _StubSnapshotStage:
        name = "accounts.snapshot"
        version = "stub-v1"
        required_for = frozenset({"accounts"})
        dependencies = ()

        def run(self, _context: StageContext) -> StageResult:
            return StageResult(artifacts=w_refs)

    class _StubPublishStage:
        name = "snapshot.publish"
        version = "snapshot-v2"
        required_for = frozenset({"accounts"})
        dependencies = ("accounts.nav",)

        def publication_visible(self, run_id: str) -> bool:
            return w_snapshots.was_published(run_id)

        def run(self, context: StageContext) -> StageResult:
            previous = w_snapshots.latest()
            by_key = {ref.key: ref for ref in previous.manifest.artifacts} if previous else {}
            for aid in context.upstream_artifact_ids:
                ref = w_artifacts.get_ref(aid)
                by_key[ref.key] = ref
            published = w_snapshots.publish(
                scope="accounts",
                source=f"{context.trigger}:{context.job_id}",
                artifacts=list(by_key.values()),
                prepare=context.prepare_publication,
            )
            return StageResult(metadata={"snapshot_run_id": published.manifest.run_id})

    orig_w_collect = w_snapshots.collect_artifact_ids
    w_calls = 0

    def fail_first_worker_scan(*args, **kwargs):
        nonlocal w_calls
        w_calls += 1
        if w_calls == 1:
            raise PermissionError("archive manifest unreadable")
        return orig_w_collect(*args, **kwargs)

    registry = StageRegistry([_StubSnapshotStage(), w_stage, _StubPublishStage()])
    try:
        job_fail = queue.enqueue(
            "accounts",
            trigger="on_demand",
            stages=[
                ("accounts.snapshot", "stub-v1"),
                ("accounts.nav", AccountNavStage.version),
                ("snapshot.publish", "snapshot-v2"),
            ],
        )
        worker = DurableWorker(queue, registry, worker_id="w-archive-fault")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(w_snapshots, "collect_artifact_ids", fail_first_worker_scan)
                assert worker.run_once() is True
            failed_job = queue.get(job_fail.job_id)
            assert failed_job.status == JobStatus.FAILED
            assert failed_job.error_code == "account.nav_reconstruction_failed"
            assert "account A:" in (failed_job.error_message or "")
            assert w_snapshots.latest() is not None
            still_v6 = next(
                ref
                for ref in w_snapshots.latest().manifest.artifacts
                if ref.key == "account/nav/daily_nav_a.csv"
            )
            assert still_v6.producer_version == "nav-v6"

            job_ok = queue.enqueue(
                "accounts",
                trigger="on_demand",
                stages=[
                    ("accounts.snapshot", "stub-v1"),
                    ("accounts.nav", AccountNavStage.version),
                    ("snapshot.publish", "snapshot-v2"),
                ],
            )
            assert worker.run_once() is True
            ok_job = queue.get(job_ok.job_id)
            assert ok_job.status == JobStatus.SUCCEEDED
        finally:
            worker.close()
    finally:
        db.close()

    published_latest = w_snapshots.latest()
    assert published_latest is not None
    published_nav_ref = next(
        ref
        for ref in published_latest.manifest.artifacts
        if ref.key == "account/nav/daily_nav_a.csv"
    )
    assert published_nav_ref.producer_version == AccountNavStage.version
    assert w_artifacts.get_bytes(published_nav_ref.artifact_id).path.read_bytes() == arch_base_bytes


def test_v6_migration_archive_scan_leaves_dates_unindexed_isolates_accounts_and_keeps_control_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, date, datetime

    from trading_max.application.nav_stages import _HistoricalObservationLookup

    state_root = tmp_path / "state"
    for profile in ("invest", "isa"):
        exports_dir = state_root / "trading212" / profile / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        export_path = _sample_ledger(exports_dir / "ledger.csv")
        (state_root / "trading212" / profile / "latest_export.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profile": profile,
                    "csv": {"path": str(export_path.relative_to(state_root / "trading212"))},
                }
            ),
            encoding="utf-8",
        )

    artifacts = ContentAddressedArtifactStore(state_root / "artifacts")
    snapshots = SnapshotStore(state_root, artifacts=artifacts)
    arch_a = artifacts.put_json(
        key="raw/trading212/invest.json",
        as_of="2026-01-06",
        payload={
            "fetched_at": "2026-01-06T20:00:00Z",
            "account": {
                "total_value": "110.00",
                "cash_available": "50.00",
                "cash_reserved_for_orders": "0",
                "cash_in_pies": "0",
                "investments_value": "60.00",
            },
        },
    ).ref
    arch_b = artifacts.put_json(
        key="raw/trading212/isa.json",
        as_of="2026-01-07",
        payload={
            "fetched_at": "2026-01-07T20:00:00Z",
            "account": {
                "total_value": "110.03",
                "cash_available": "50.00",
                "cash_reserved_for_orders": "0",
                "cash_in_pies": "0",
                "investments_value": "60.00",
            },
        },
    ).ref
    snapshots.publish(
        scope="accounts",
        source="hist",
        created_at=datetime(2026, 1, 7, 20, 0, tzinfo=UTC),
        artifacts=[arch_a, arch_b],
    )

    v6_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        "ValuationSource,ObservedAt,PerformanceStatus\n"
    )
    v6_a = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.000000000000,1.100000000000,0.000000000000,broker_native,2026-01-06T20:00:00+00:00,eligible\n"
    ).encode()
    v6_b = (
        v6_header
        + "2026-01-07,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.000000000000,1.100000000000,0.000000000000,broker_native,2026-01-07T20:00:00+00:00,eligible\n"
    ).encode()
    v6_a_ref = artifacts.put_bytes(
        key="account/nav/daily_nav_a.csv",
        content=v6_a,
        kind="nav_series",
        media_type="text/csv",
        producer_version="nav-v6",
    ).ref
    v6_b_ref = artifacts.put_bytes(
        key="account/nav/daily_nav_b.csv",
        content=v6_b,
        kind="nav_series",
        media_type="text/csv",
        producer_version="nav-v6",
    ).ref
    snapshots.publish(
        scope="accounts",
        source="v6-seed",
        created_at=datetime(2026, 1, 9, 21, 0, tzinfo=UTC),
        artifacts=[v6_a_ref, v6_b_ref],
    )

    # 1. Direct lookup verification: failed scan leaves dates un-indexed; empty scan indexes them.
    lookup = _HistoricalObservationLookup(
        artifacts=artifacts,
        snapshots=snapshots,
        state_root=state_root,
        accounts=(("A", "invest"), ("B", "isa")),
        previous_refs={
            "account/nav/daily_nav_a.csv": v6_a_ref,
            "account/nav/daily_nav_b.csv": v6_b_ref,
        },
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            snapshots,
            "collect_artifact_ids",
            lambda **_kw: (_ for _ in ()).throw(PermissionError("blocked")),
        )
        with pytest.raises(PermissionError):
            lookup.prepare_fallback("invest", frozenset({date(2026, 1, 6)}))
    assert lookup._manifest_index is None
    assert lookup._indexed_dates_by_key == {}

    # Retry succeeds and marks those dates indexed (so a repeat call does not re-scan).
    collect_count = 0
    orig_collect = snapshots.collect_artifact_ids

    def spy_collect(*args, **kwargs):
        nonlocal collect_count
        collect_count += 1
        return orig_collect(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(snapshots, "collect_artifact_ids", spy_collect)
        lookup.prepare_fallback("invest", frozenset({date(2026, 1, 6)}))
        lookup.prepare_fallback("invest", frozenset({date(2026, 1, 6)}))
        # Empty-match scan for a date with no artifacts still marks that date indexed.
        lookup.prepare_fallback("invest", frozenset({date(2026, 1, 5)}))
        lookup.prepare_fallback("invest", frozenset({date(2026, 1, 5)}))
    assert collect_count == 2
    assert len(lookup.fallback_raw_observations("invest", date(2026, 1, 6), None)) == 1
    assert lookup.fallback_raw_observations("invest", date(2026, 1, 5), None) == []

    # 2. Multi-account stage isolation: one-shot PermissionError fails only account A,
    # leaves B's dates un-indexed so B retries, and still blocks atomic publication.
    account_refs = tuple(
        artifacts.put_json(
            key=f"account/{profile}.json",
            payload={
                "fetched_at": "2026-01-12T20:00:00Z",
                "total_value_gbp": "110.03",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref.artifact_id
        for profile in ("invest", "isa")
    )
    stage = AccountNavStage(
        artifacts, snapshots, state_root=state_root, history_loader=_range_prices
    )
    one_shot_calls = 0

    def fail_first_account_only(*args, **kwargs):
        nonlocal one_shot_calls
        one_shot_calls += 1
        if one_shot_calls == 1:
            raise PermissionError("blocked once")
        return orig_collect(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(snapshots, "collect_artifact_ids", fail_first_account_only)
        with pytest.raises(StageExecutionError) as one_failed:
            stage.run(
                StageContext(
                    job_id="one-shot-multi",
                    scope="accounts",
                    upstream_artifact_ids=account_refs,
                )
            )
    assert one_shot_calls == 2
    assert one_failed.value.code == "account.nav_reconstruction_failed"
    assert "account A:" in str(one_failed.value)
    assert "account B:" not in str(one_failed.value)

    # Persistent PermissionError reports BOTH affected accounts and preserves v6 snapshot.
    with monkeypatch.context() as patch:
        patch.setattr(
            snapshots,
            "collect_artifact_ids",
            lambda **_kw: (_ for _ in ()).throw(PermissionError("archive unreadable")),
        )
        with pytest.raises(StageExecutionError, match=r"account A: .*account B: ") as both_failed:
            stage.run(
                StageContext(
                    job_id="persistent-multi",
                    scope="accounts",
                    upstream_artifact_ids=account_refs,
                )
            )
    assert both_failed.value.code == "account.nav_reconstruction_failed"

    # Unreadable individual manifest.json or archived artifact file also fails closed and recovers.
    hist_manifest = next(
        p
        for p in (state_root / "snapshots").glob("*/manifest.json")
        if p.parent.name.startswith("20260107")
    )
    orig_read_bytes = Path.read_bytes
    for blocked_target in (hist_manifest, artifacts.path_for(arch_a.artifact_id)):
        blocked_once = False

        def block_target_once(self: Path, target=blocked_target) -> bytes:
            nonlocal blocked_once
            if not blocked_once and self == target:
                blocked_once = True
                raise PermissionError("target unreadable")
            return orig_read_bytes(self)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", block_target_once)
            with pytest.raises(StageExecutionError, match=r"account A:") as file_err:
                stage.run(
                    StageContext(
                        job_id=f"file-err-{blocked_target.name}",
                        scope="accounts",
                        upstream_artifact_ids=account_refs,
                    )
                )
        assert file_err.value.code == "account.nav_reconstruction_failed"
        assert blocked_once is True

    # 3. Cancellation and shutdown errors raised during archive scan propagate unchanged.
    for control_exc in (
        WorkerShutdown("stop"),
        PublicationCancelled("cancel"),
        QueueConflict("lease lost"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(
                snapshots,
                "collect_artifact_ids",
                lambda _exc=control_exc, **_kw: (_ for _ in ()).throw(_exc),
            )
            with pytest.raises(type(control_exc)):
                stage.run(
                    StageContext(
                        job_id="control-scan",
                        scope="accounts",
                        upstream_artifact_ids=account_refs,
                    )
                )


def test_v6_migration_chunked_and_packed_read_failures_preserve_v6_and_recover_after_chmod(
    tmp_path: Path,
) -> None:
    import gzip
    import os
    from datetime import UTC, date, datetime

    from trading_max.application.nav_stages import _HistoricalObservationLookup
    from trading_max.infrastructure import ArtifactIntegrityError

    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("requires POSIX non-root file permissions")

    v6_header = (
        "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,"
        "ValuationSource,ObservedAt,PerformanceStatus\n"
    )
    v6_timestamped = (
        v6_header
        + "2026-01-06,50.00000000,60.00000000,110.00000000,0.00000000,0.00000000,0.000000000000,1.100000000000,0.000000000000,broker_native,2026-01-06T20:00:00+00:00,eligible\n"
    ).encode()

    # >64 KiB synthetic broker positions list forces storage_mode="chunked" to emit real JSON chunks.
    large_positions = [
        {"ticker": f"POS{i:04d}", "quantity": "1.0", "note": "synthetic-broker-original"}
        for i in range(1100)
    ]

    def publish_stage_outputs(
        artifacts: ContentAddressedArtifactStore,
        snapshots: SnapshotStore,
        result,
        upstream_refs,
        *,
        source: str,
        created_at: datetime,
    ) -> None:
        previous = snapshots.latest()
        by_key = {ref.key: ref for ref in previous.manifest.artifacts} if previous else {}
        for ref in upstream_refs:
            by_key[ref.key] = ref
        for ref in result.artifacts:
            by_key[ref.key] = ref
        snapshots.publish(
            scope="accounts",
            source=source,
            created_at=created_at,
            artifacts=list(by_key.values()),
        )

    def current_account_ref(artifacts: ContentAddressedArtifactStore, fetched_at: str):
        return artifacts.put_json(
            key="account/invest.json",
            payload={
                "fetched_at": fetched_at,
                "total_value_gbp": "110.03",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref

    def build_chunked_state(
        name: str,
        *,
        include_disk_conflict: bool,
        archive_total: str,
        multi_account: bool = False,
    ):
        state_root = tmp_path / name
        profiles = ("invest", "isa") if multi_account else ("invest",)
        for profile in profiles:
            exports_dir = state_root / "trading212" / profile / "exports"
            exports_dir.mkdir(parents=True, exist_ok=True)
            export_path = _sample_ledger(exports_dir / "ledger.csv")
            (state_root / "trading212" / profile / "latest_export.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "profile": profile,
                        "csv": {"path": str(export_path.relative_to(state_root / "trading212"))},
                    }
                ),
                encoding="utf-8",
            )
        if include_disk_conflict:
            snaps_dir = state_root / "trading212" / "invest" / "snapshots"
            snaps_dir.mkdir(parents=True, exist_ok=True)
            (snaps_dir / "snapshot_20260106T200000Z.json").write_text(
                json.dumps(
                    {
                        "fetched_at_utc": "2026-01-06T20:00:00Z",
                        "account_summary": {
                            "currency": "GBP",
                            "totalValue": "110.03",
                            "cash": {
                                "availableToTrade": "50.00",
                                "reservedForOrders": "0",
                                "inPies": "0",
                            },
                            "investments": {"currentValue": "60.00"},
                        },
                    }
                ),
                encoding="utf-8",
            )
        artifacts = ContentAddressedArtifactStore(state_root / "artifacts", storage_mode="chunked")
        snapshots = SnapshotStore(state_root, artifacts=artifacts)
        arch_invest = artifacts.put_json(
            key="raw/trading212/invest.json",
            as_of="2026-01-06",
            payload={
                "fetched_at": "2026-01-06T20:00:00Z",
                "account": {
                    "total_value": archive_total,
                    "cash_available": "50.00",
                    "cash_reserved_for_orders": "0",
                    "cash_in_pies": "0",
                    "investments_value": "60.00",
                },
                "positions": large_positions,
            },
        )
        descriptor = artifacts.descriptor(arch_invest.ref.artifact_id)
        assert descriptor is not None and descriptor["$format"] == "trading-max-json-v1"
        chunk_paths = artifacts.physical_paths(descriptor)
        assert chunk_paths

        hist_refs = [arch_invest.ref]
        if multi_account:
            hist_refs.append(
                artifacts.put_json(
                    key="raw/trading212/isa.json",
                    as_of="2026-01-06",
                    payload={
                        "fetched_at": "2026-01-06T20:00:00Z",
                        "account": {
                            "total_value": "110.04",
                            "cash_available": "50.00",
                            "cash_reserved_for_orders": "0",
                            "cash_in_pies": "0",
                            "investments_value": "60.00",
                        },
                    },
                ).ref
            )
        snapshots.publish(
            scope="accounts",
            source="hist-0",
            created_at=datetime(2026, 1, 6, 20, 0, tzinfo=UTC),
            artifacts=hist_refs,
        )
        v6_refs = [
            artifacts.put_bytes(
                key="account/nav/daily_nav_a.csv",
                content=v6_timestamped,
                kind="nav_series",
                media_type="text/csv",
                producer_version="nav-v6",
            ).ref
        ]
        if multi_account:
            v6_refs.append(
                artifacts.put_bytes(
                    key="account/nav/daily_nav_b.csv",
                    content=v6_timestamped,
                    kind="nav_series",
                    media_type="text/csv",
                    producer_version="nav-v6",
                ).ref
            )
        snapshots.publish(
            scope="accounts",
            source="v6-seed",
            created_at=datetime(2026, 1, 9, 21, 0, tzinfo=UTC),
            artifacts=v6_refs,
        )
        selection_ref = artifacts.put_json(
            key="account/selection.json",
            payload={"profiles": list(profiles)},
        ).ref
        return state_root, artifacts, snapshots, selection_ref, arch_invest.ref, chunk_paths

    def read_outputs(artifacts: ContentAddressedArtifactStore, result) -> tuple[bytes, dict]:
        nav_ref = next(ref for ref in result.artifacts if ref.key == "account/nav/daily_nav_a.csv")
        flow_ref = next(
            ref for ref in result.artifacts if ref.key == "account/nav/cash_flows_a.json"
        )
        return (
            artifacts.get_bytes(nav_ref.artifact_id).path.read_bytes(),
            artifacts.get_json(flow_ref.artifact_id).payload,
        )

    # 1. Reviewer chunked counterexamples (chmod 000 on real JSON chunk + 2026-01-22 recovery rebuild):
    #    (a) split conflict (110.03 disk vs 110.00 chunked archive) -> keeps 110.00 / 0 / 0
    #    (b) archive-only proof (no disk file vs 110.03 chunked archive) -> recovers 110.03 / +0.03 / 0.000272727273
    for case_name, include_disk, archive_total, exp_nav, exp_res, exp_ret in (
        ("chunk-conflict", True, "110.00", "110.00000000", "0.00000000", "0.000000000000"),
        (
            "chunk-archive-only",
            False,
            "110.03",
            "110.03000000",
            "0.03000000",
            "0.000272727273",
        ),
    ):
        base_root, base_artifacts, base_snapshots, base_sel, _, _ = build_chunked_state(
            f"{case_name}-base",
            include_disk_conflict=include_disk,
            archive_total=archive_total,
        )
        base_stage = AccountNavStage(
            base_artifacts, base_snapshots, state_root=base_root, history_loader=_range_prices
        )
        base_curr = current_account_ref(base_artifacts, "2026-01-22T20:00:00Z")
        base_res = base_stage.run(
            StageContext(
                job_id=f"{case_name}-base",
                scope="accounts",
                upstream_artifact_ids=(base_sel.artifact_id, base_curr.artifact_id),
            )
        )
        publish_stage_outputs(
            base_artifacts,
            base_snapshots,
            base_res,
            (base_sel, base_curr),
            source=f"{case_name}-base",
            created_at=datetime(2026, 1, 22, 20, 1, tzinfo=UTC),
        )
        base_csv, base_flows = read_outputs(base_artifacts, base_res)
        base_row_06 = {row["Date"]: row for row in csv.DictReader(io.StringIO(base_csv.decode()))}[
            "2026-01-06"
        ]
        assert base_row_06["SyntheticNAVGBP"] == exp_nav
        assert base_row_06["BrokerResidualGBP"] == exp_res
        assert base_row_06["DailyReturn"] == exp_ret
        assert base_row_06["PerformanceStatus"] == "eligible"

        fault_root, fault_artifacts, fault_snapshots, fault_sel, _arch_ref, chunks = (
            build_chunked_state(
                f"{case_name}-fault",
                include_disk_conflict=include_disk,
                archive_total=archive_total,
            )
        )
        fault_stage = AccountNavStage(
            fault_artifacts, fault_snapshots, state_root=fault_root, history_loader=_range_prices
        )
        curr_0112 = current_account_ref(fault_artifacts, "2026-01-12T20:00:00Z")
        target_chunk = chunks[0]
        target_chunk.chmod(0o000)
        try:
            with pytest.raises(StageExecutionError, match=r"account A:") as exc_info:
                fault_stage.run(
                    StageContext(
                        job_id=f"{case_name}-fail",
                        scope="accounts",
                        upstream_artifact_ids=(fault_sel.artifact_id, curr_0112.artifact_id),
                    )
                )
            assert exc_info.value.code == "account.nav_reconstruction_failed"
            latest_after_fail = fault_snapshots.latest()
            assert latest_after_fail is not None
            kept_ref = next(
                ref
                for ref in latest_after_fail.manifest.artifacts
                if ref.key == "account/nav/daily_nav_a.csv"
            )
            assert kept_ref.producer_version == "nav-v6"
            kept_rows = {
                row["Date"]: row
                for row in csv.DictReader(
                    io.StringIO(fault_artifacts.get_bytes(kept_ref.artifact_id).path.read_text())
                )
            }
            assert kept_rows["2026-01-06"]["SyntheticNAVGBP"] == "110.00000000"
        finally:
            target_chunk.chmod(0o644)

        # After restoring chunk permissions, cross-day rebuild on 2026-01-22 matches fault-free byte-for-byte.
        curr_0122 = current_account_ref(fault_artifacts, "2026-01-22T20:00:00Z")
        recovered_res = fault_stage.run(
            StageContext(
                job_id=f"{case_name}-recover",
                scope="accounts",
                upstream_artifact_ids=(fault_sel.artifact_id, curr_0122.artifact_id),
            )
        )
        publish_stage_outputs(
            fault_artifacts,
            fault_snapshots,
            recovered_res,
            (fault_sel, curr_0122),
            source=f"{case_name}-recover",
            created_at=datetime(2026, 1, 22, 20, 1, tzinfo=UTC),
        )
        recovered_csv, recovered_flows = read_outputs(fault_artifacts, recovered_res)
        assert recovered_csv == base_csv
        assert recovered_flows == base_flows

    # 2. Physical pack read paths (packed chunks + packed artifact envelope + missing pack index).
    #    (a) Packed chunks: loose json-chunks packed into object-packs and unlinked; chmod 000 on .pack.
    p_root, p_artifacts, p_snapshots, p_sel, _p_arch_ref, p_chunks = build_chunked_state(
        "packed-chunks-fault", include_disk_conflict=False, archive_total="110.03"
    )
    p_artifacts.packs.add({"json/" + p.stem: gzip.decompress(p.read_bytes()) for p in p_chunks})
    for p in p_chunks:
        p.unlink()
    p_pack = p_artifacts.packs.source("json/" + p_chunks[0].stem)
    p_stage = AccountNavStage(
        p_artifacts, p_snapshots, state_root=p_root, history_loader=_range_prices
    )
    p_curr = current_account_ref(p_artifacts, "2026-01-22T20:00:00Z")
    p_pack.chmod(0o000)
    try:
        with pytest.raises(StageExecutionError, match=r"account A:") as pack_err:
            p_stage.run(
                StageContext(
                    job_id="packed-chunks-fail",
                    scope="accounts",
                    upstream_artifact_ids=(p_sel.artifact_id, p_curr.artifact_id),
                )
            )
        assert pack_err.value.code == "account.nav_reconstruction_failed"
        assert (
            next(
                ref
                for ref in p_snapshots.latest().manifest.artifacts
                if ref.key == "account/nav/daily_nav_a.csv"
            ).producer_version
            == "nav-v6"
        )
    finally:
        p_pack.chmod(0o600)

    # Also test missing object-packs/index.sqlite3 while sealed pack exists -> fails closed, rebuilds cleanly.
    p_artifacts.packs.close()
    saved_index = p_artifacts.packs.index.read_bytes()
    p_artifacts.packs.index.unlink()
    try:
        with pytest.raises(StageExecutionError, match=r"account A:") as idx_err:
            p_stage.run(
                StageContext(
                    job_id="packed-index-missing",
                    scope="accounts",
                    upstream_artifact_ids=(p_sel.artifact_id, p_curr.artifact_id),
                )
            )
        assert idx_err.value.code == "account.nav_reconstruction_failed"
    finally:
        if not p_artifacts.packs.index.exists():
            p_artifacts.packs.index.write_bytes(saved_index)
            p_artifacts.packs.rebuild()
    p_recovered = p_stage.run(
        StageContext(
            job_id="packed-chunks-recover",
            scope="accounts",
            upstream_artifact_ids=(p_sel.artifact_id, p_curr.artifact_id),
        )
    )
    p_csv, p_flows = read_outputs(p_artifacts, p_recovered)
    assert p_csv == base_csv
    assert p_flows == base_flows

    #    (b) Packed artifact envelope: loose sha256/<aid> packed into object-packs and unlinked; chmod 000 on .pack.
    e_root, e_artifacts, e_snapshots, e_sel, e_arch_ref, _ = build_chunked_state(
        "packed-envelope-fault", include_disk_conflict=False, archive_total="110.03"
    )
    e_loose = e_artifacts.path_for(e_arch_ref.artifact_id)
    e_artifacts.packs.add({"artifact/" + e_arch_ref.artifact_id: e_loose.read_bytes()})
    e_loose.unlink()
    e_pack = e_artifacts.packs.source("artifact/" + e_arch_ref.artifact_id)
    e_stage = AccountNavStage(
        e_artifacts, e_snapshots, state_root=e_root, history_loader=_range_prices
    )
    e_curr = current_account_ref(e_artifacts, "2026-01-22T20:00:00Z")
    e_pack.chmod(0o000)
    try:
        with pytest.raises(StageExecutionError, match=r"account A:") as env_err:
            e_stage.run(
                StageContext(
                    job_id="packed-envelope-fail",
                    scope="accounts",
                    upstream_artifact_ids=(e_sel.artifact_id, e_curr.artifact_id),
                )
            )
        assert env_err.value.code == "account.nav_reconstruction_failed"
    finally:
        e_pack.chmod(0o600)
    e_recovered = e_stage.run(
        StageContext(
            job_id="packed-envelope-recover",
            scope="accounts",
            upstream_artifact_ids=(e_sel.artifact_id, e_curr.artifact_id),
        )
    )
    e_csv, e_flows = read_outputs(e_artifacts, e_recovered)
    assert e_csv == base_csv
    assert e_flows == base_flows

    # 3. Direct lookup & multi-account & corrupt gzip semantics:
    #    - chmod 000 on chunk must NOT cache artifact as None in _evidence_cache; retry on same lookup succeeds.
    #    - multi-account reports only affected account A while blocking atomic publication.
    #    - corrupt gzip / ENOENT chunk still caches None under existing semantics.
    m_root, m_artifacts, m_snapshots, m_sel, m_arch_ref, m_chunks = build_chunked_state(
        "chunk-lookup-multi",
        include_disk_conflict=True,
        archive_total="110.00",
        multi_account=True,
    )
    lookup = _HistoricalObservationLookup(
        artifacts=m_artifacts,
        snapshots=m_snapshots,
        state_root=m_root,
        accounts=(("A", "invest"), ("B", "isa")),
        previous_refs={
            ref.key: ref
            for ref in m_snapshots.latest().manifest.artifacts
            if ref.key.startswith("account/nav/daily_nav_")
        },
    )
    lookup.prepare_fallback("invest", frozenset({date(2026, 1, 6)}))
    m_chunk = m_chunks[0]
    m_chunk.chmod(0o000)
    try:
        with pytest.raises(ArtifactIntegrityError):
            lookup.fallback_raw_observations("invest", date(2026, 1, 6), None)
        assert m_arch_ref.artifact_id not in lookup._evidence_cache

        # Multi-account stage reports only account A and leaves v6 untouched.
        m_curr_a = current_account_ref(m_artifacts, "2026-01-12T20:00:00Z")
        m_curr_b = m_artifacts.put_json(
            key="account/isa.json",
            payload={
                "fetched_at": "2026-01-12T20:00:00Z",
                "total_value_gbp": "110.04",
                "cash_gbp": "50.00",
                "investments_value_gbp": "60.00",
                "positions": [
                    {
                        "ticker": "AAA",
                        "isin": "US0000000001",
                        "quantity": 10.0,
                        "price_currency": "USD",
                    }
                ],
            },
        ).ref
        m_stage = AccountNavStage(
            m_artifacts, m_snapshots, state_root=m_root, history_loader=_range_prices
        )
        with pytest.raises(StageExecutionError) as m_err:
            m_stage.run(
                StageContext(
                    job_id="multi-chunk-fail",
                    scope="accounts",
                    upstream_artifact_ids=(
                        m_sel.artifact_id,
                        m_curr_a.artifact_id,
                        m_curr_b.artifact_id,
                    ),
                )
            )
        assert m_err.value.code == "account.nav_reconstruction_failed"
        assert "account A:" in str(m_err.value)
        assert "account B:" not in str(m_err.value)
        assert (
            next(
                ref
                for ref in m_snapshots.latest().manifest.artifacts
                if ref.key == "account/nav/daily_nav_a.csv"
            ).producer_version
            == "nav-v6"
        )
    finally:
        m_chunk.chmod(0o644)

    # Same lookup instance retries and succeeds once chunk permissions return.
    recovered_obs = lookup.fallback_raw_observations("invest", date(2026, 1, 6), None)
    assert len(recovered_obs) == 1
    assert str(recovered_obs[0].total) == "110.00"

    # Corrupt gzip bytes (chunk and compressed_json) and missing chunk (ENOENT) still follow
    # existing semantics (return None and cache invalid/missing), not storage read error.
    corrupt_lookup = _HistoricalObservationLookup(
        artifacts=m_artifacts,
        snapshots=m_snapshots,
        state_root=m_root,
        accounts=(("A", "invest"),),
        previous_refs={},
    )
    corrupt_lookup.prepare_fallback("invest", frozenset({date(2026, 1, 6)}))
    m_chunk.write_bytes(b"corrupt-gzip-bytes")
    assert corrupt_lookup.fallback_raw_observations("invest", date(2026, 1, 6), None) == []
    assert corrupt_lookup._evidence_cache[m_arch_ref.artifact_id] is None

    enoent_lookup = _HistoricalObservationLookup(
        artifacts=m_artifacts,
        snapshots=m_snapshots,
        state_root=m_root,
        accounts=(("A", "invest"),),
        previous_refs={},
    )
    enoent_lookup.prepare_fallback("invest", frozenset({date(2026, 1, 6)}))
    m_chunk.unlink()
    assert enoent_lookup.fallback_raw_observations("invest", date(2026, 1, 6), None) == []
    assert enoent_lookup._evidence_cache[m_arch_ref.artifact_id] is None

    comp_root = tmp_path / "compressed-corrupt"
    comp_artifacts = ContentAddressedArtifactStore(
        comp_root / "artifacts", storage_mode="compressed"
    )
    comp_snapshots = SnapshotStore(comp_root, artifacts=comp_artifacts)
    comp_ref = comp_artifacts.put_json(
        key="raw/trading212/invest.json",
        as_of="2026-01-06",
        payload={
            "fetched_at": "2026-01-06T20:00:00Z",
            "account": {
                "total_value": "110.00",
                "cash_available": "50.00",
                "cash_reserved_for_orders": "0",
                "cash_in_pies": "0",
                "investments_value": "60.00",
            },
            "positions": large_positions,
        },
    ).ref
    comp_snapshots.publish(
        scope="accounts",
        source="comp-hist",
        created_at=datetime(2026, 1, 6, 20, 0, tzinfo=UTC),
        artifacts=[comp_ref],
    )
    comp_path = comp_artifacts.path_for(comp_ref.artifact_id)
    comp_bytes = bytearray(comp_path.read_bytes())
    comp_bytes[-6] ^= 0xFF
    comp_path.write_bytes(bytes(comp_bytes))
    comp_lookup = _HistoricalObservationLookup(
        artifacts=comp_artifacts,
        snapshots=comp_snapshots,
        state_root=comp_root,
        accounts=(("A", "invest"),),
        previous_refs={},
    )
    comp_lookup.prepare_fallback("invest", frozenset({date(2026, 1, 6)}))
    assert comp_lookup.fallback_raw_observations("invest", date(2026, 1, 6), None) == []
    assert comp_lookup._evidence_cache[comp_ref.artifact_id] is None
