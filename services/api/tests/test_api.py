from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from trading_max.analytics.account_review import build_account_review

from services.api.trading_max_api import app as app_module
from services.api.trading_max_api.app import create_app
from services.api.trading_max_api.artifacts import ArtifactStore
from services.api.trading_max_api.assistant_settings import ASSISTANT_CONSENT_REVISION
from services.api.trading_max_api.config import Settings
from services.api.trading_max_api.credentials import InMemoryCredentialStore
from services.api.trading_max_api.models import SecuritySearchResult
from services.api.trading_max_api.provider_runtime import ProviderRuntimeError
from services.api.trading_max_api.research import ResearchLedger
from services.api.trading_max_api.routes.system import backup_freshness
from services.api.trading_max_api.typed_analysis import TypedAnalysisManager
from services.api.trading_max_api.watchlist import WatchlistStore


def _fixture_watchlist(data_root: Path) -> WatchlistStore:
    watchlist = WatchlistStore(data_root)
    for ticker, name, figi in (
        ("BE", "Bloom Energy Corp", "BBG001BBH6X2"),
        ("NVDA", "NVIDIA Corp", "BBG000BBJQV0"),
    ):
        watchlist.add(
            SecuritySearchResult(
                ticker=ticker,
                name=name,
                exchange="NASDAQ" if ticker == "NVDA" else "NYSE",
                bloomberg_ticker=f"{ticker} US Equity",
                figi=figi,
            )
        )
    return watchlist


def test_overview_serializes_fund_flags_after_live_positions_replace_snapshot_positions(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    lookthrough_path = report / "lookthrough_metrics.json"
    lookthrough = json.loads(lookthrough_path.read_text())
    fund_isin = "IE000000TEST"
    lookthrough["fundPositions"] = [{"ticker": "XUSE", "isin": fund_isin}]
    lookthrough_path.write_text(json.dumps(lookthrough))
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    previous = store.immutable_snapshots.latest()
    assert previous is not None
    broker = store.read_json(previous.manifest.run_id, "account/broker_snapshot_metrics.json")
    isa = broker["accounts"]["B"]
    observed_at = "2026-08-01T20:10:00Z"
    live = store.immutable_artifacts.put_json(
        key="account/intraday/broker_values.json",
        payload={
            "generated_at_utc": observed_at,
            "accounts": {
                "B": {
                    **isa,
                    "fetched_at": observed_at,
                    "positions_status": "verified",
                    "checks": {"positions_match_investments": True},
                    # The latest position uses a different ticker, but its ISIN still
                    # joins it to the fund already identified by the look-through.
                    "positions": [{**isa["positions"][0], "ticker": "SYNETF", "isin": fund_isin}],
                },
            },
        },
        kind="account_intraday_value",
        producer_version="test",
    )
    store.immutable_snapshots.publish(
        scope="intraday", source="test", artifacts=[*previous.manifest.artifacts, live]
    )
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=False,
            dashboard_prewarm_seconds=0,
        )
    )
    with TestClient(app) as client:
        response = client.get("/v1/dashboard/lens/overview?detail=summary")

    assert response.status_code == 200
    holdings = {holding["ticker"]: holding for holding in response.json()["holdings"]}
    assert set(holdings) == {"BE", "SYNETF"}
    assert holdings["SYNETF"]["isFund"] is True
    assert holdings["BE"]["isFund"] is False


def test_api_bootstraps_and_serves_dashboard(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    _fixture_watchlist(tmp_path / "runtime")
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
        )
    )
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["worker"]["healthy"] is True
        assert health.json()["queue"]["succeeded"] >= 0
        ready = client.get("/ready")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert client.get("/v1/dashboard").json()["totalValueGbp"] == 2000
        overview_lens = client.get("/v1/dashboard/lens/overview").json()
        assert overview_lens["view"] == "overview"
        assert overview_lens["totalValueGbp"] == 2000
        assert "accountReport" not in overview_lens
        positions_lens = client.get("/v1/dashboard/lens/holdings-positions").json()
        assert positions_lens["holdings"]
        assert {account["code"] for account in positions_lens["accounts"]} == {"A", "B"}
        assert positions_lens["totalUnrealizedPnlGbp"] == 100
        assert "nav" not in positions_lens
        lookthrough_lens = client.get("/v1/dashboard/lens/holdings-lookthrough").json()
        assert lookthrough_lens["lookthrough"]["available"] is True
        analytics_lens = client.get("/v1/dashboard/lens/analytics").json()
        assert analytics_lens["nav"]
        assert set(analytics_lens["benchmarkSeries"]) == {"VOO", "QQQ", "VT"}
        nav_start = analytics_lens["nav"][0]["date"][:10]
        nav_end = analytics_lens["nav"][-1]["date"][:10]
        assert all(
            nav_start <= point["date"][:10] <= nav_end
            for points in analytics_lens["benchmarkSeries"].values()
            for point in points
        )
        assert "lookthrough" not in analytics_lens
        review_lens = client.get("/v1/dashboard/lens/review").json()
        assert review_lens["view"] == "review"
        assert review_lens["accounts"]
        assert review_lens["risk"]
        assert "nav" not in review_lens
        assert "benchmarkSeries" not in review_lens
        account_lens = client.get("/v1/dashboard/lens/account-analysis?account=A").json()
        assert account_lens["selectedAccount"]["code"] == "A"
        assert account_lens["selectedAccountAnalysis"]["account"] == "A"
        cfd_account_lens = client.get("/v1/dashboard/lens/account-analysis?account=C")
        assert cfd_account_lens.status_code == 200
        assert cfd_account_lens.json()["view"] == "account-analysis"
        assert client.get("/v1/snapshots/latest").status_code == 200
        research = client.get("/v1/research?ticker=BE").json()
        assert research["selected"]["ticker"] == "BE"
        assert research["selected"]["latestEvent"]["eventType"] == "earnings"
        assert "priceSeries" not in research["selected"]["technical"]
        shell = client.get("/v1/research/shell").json()
        assert shell["status"]["runId"] == research["status"]["runId"]
        assert {item["ticker"] for item in shell["instruments"]} == {"BE", "NVDA"}
        assert "selected" not in shell
        valuation_lens = client.get("/v1/research/BE/lens/valuation").json()
        assert valuation_lens["view"] == "valuation"
        assert valuation_lens["valuation"]["ticker"] == "BE"
        assert valuation_lens["technical"] is None
        fundamentals_lens = client.get("/v1/research/BE/lens/fundamentals").json()
        assert fundamentals_lens["fundamentals"]["ticker"] == "BE"
        assert fundamentals_lens["financials"] is not None
        options_lens = client.get("/v1/research/BE/lens/options").json()
        assert options_lens["options"]["ticker"] == "BE"
        assert options_lens["valuation"] is None
        prices = client.get("/v1/research/BE/prices?limit=2")
        assert prices.status_code == 200
        assert prices.json()["ticker"] == "BE"
        assert len(prices.json()["points"]) <= 2
        assert client.get("/v1/research/status").status_code == 200
        instruments = client.get("/v1/research/instruments").json()
        assert len(instruments) == 2
        assert any(item["ticker"] == "BE" for item in instruments)
        assert all(item["ticker"] != "GOOGL" for item in instruments)
        watchlist = client.get("/v1/watchlist").json()
        assert len(watchlist["items"]) == 2
        assert watchlist["classificationSystem"] == "Trading Max LLM taxonomy"
        assert watchlist["classificationLevel"] == "Research theme"
        assert watchlist["categories"] == []
        assert watchlist["researchThemes"] == []
        assert client.get("/v1/research/BE/timeline").status_code == 200
        assert client.get("/v1/research/BE/models").status_code == 200
        assert client.get("/v1/research/BE/alerts").status_code == 200
        assert client.get("/v1/research/BE/portfolio-impact").json()["allocationPct"] == 0.5
        assert client.get("/v1/report").status_code == 404
        refresh_state = client.get("/v1/refresh-state").json()
        assert refresh_state["nightly"]["enabled"] is False
        assert refresh_state["intraday"]["enabled"] is False
        assert refresh_state["intraday"]["intervalSeconds"] == 600
        assert refresh_state["latestFullJob"] is None
        assert refresh_state["latestIntradayJob"] is None
        assert refresh_state["alerts"]["enabled"] is False
        assert client.get("/v1/alerts/status").status_code == 200


def test_overview_lens_includes_available_intraday_observations(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    previous = store.immutable_snapshots.latest()
    assert previous is not None
    intraday = store.immutable_artifacts.put_json(
        key="account/nav/intraday_anchors.json",
        payload={
            "schema_version": 1,
            "generated_at": "2026-08-18T19:20:02Z",
            "interval_seconds": 600,
            "retention_days": 14,
            "points": [
                {
                    "observed_at": "2026-08-17T19:20:02Z",
                    "bucket_at": "2026-08-17T19:20:00Z",
                    "invest_value_gbp": 1200,
                    "isa_value_gbp": 800,
                    "total_value_gbp": 2000,
                    "invest_cash_gbp": 200,
                    "isa_cash_gbp": 100,
                    "external_flow_gbp": None,
                    "flow_status": "unverified",
                    "source_artifact_ids": [],
                },
                {
                    "observed_at": "2026-08-18T19:20:02Z",
                    "bucket_at": "2026-08-18T19:20:00Z",
                    "invest_value_gbp": 1210,
                    "isa_value_gbp": 805,
                    "total_value_gbp": 2015,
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
        artifacts=[*previous.manifest.artifacts, intraday],
    )
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
        )
    )

    with TestClient(app) as client:
        overview = client.get("/v1/dashboard/lens/overview")
        analytics = client.get("/v1/dashboard/lens/analytics")
        account_analysis = client.get("/v1/dashboard/lens/account-analysis?account=A")
        compact_review = client.get("/v1/dashboard/lens/account-analysis?account=A&detail=summary")
        scoped = client.get("/v1/dashboard/lens/analytics?range=1D&scope=invest")
        assert client.get("/v1/dashboard/lens/analytics?range=invalid").status_code == 422
        assert "intradayNav" not in compact_review.json()
        assert compact_review.json()["nav"] == account_analysis.json()["nav"]
        assert all("total" not in p and "isa" not in p for p in scoped.json()["intradayNav"])

    assert overview.status_code == 200
    observations = overview.json()["intradayNav"]
    assert len(observations) == 1
    assert observations[0]["date"] == "2026-08-18T19:20:02Z"
    assert observations[0]["total"] == 2015
    assert [point["date"] for point in analytics.json()["intradayNav"]] == [
        "2026-08-17T19:20:02Z",
        "2026-08-18T19:20:02Z",
    ]
    assert [point["date"] for point in account_analysis.json()["intradayNav"]] == [
        "2026-08-17T19:20:02Z",
        "2026-08-18T19:20:02Z",
    ]


def test_account_review_lens_states_when_the_review_was_built(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    previous = store.immutable_snapshots.latest()
    assert previous is not None
    review = build_account_review(
        account_code="A",
        account_kind="invest",
        transactions=None,
        nav_money_series=None,
        ending_holdings=None,
    )
    reviews = store.immutable_artifacts.put_json(
        key="account/account_reviews.json",
        payload={"schema_version": 1, "accounts": {"A": review}},
        kind="account_review",
        producer_version="test",
    )
    # A later snapshot carries the review forward; its time stays the review's own.
    store.immutable_snapshots.publish(
        scope="live",
        source="test",
        artifacts=[*previous.manifest.artifacts, reviews],
    )
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
        )
    )

    with TestClient(app) as client:
        invest = client.get("/v1/dashboard/lens/account-analysis?account=A&detail=summary")
        isa = client.get("/v1/dashboard/lens/account-analysis?account=B&detail=summary")

    assert invest.status_code == 200
    assert datetime.fromisoformat(invest.json()["reviewAsOf"]) == reviews.ref.generated_at
    # Without a review for the account there is no review time to state.
    assert isa.status_code == 200
    assert "reviewAsOf" not in isa.json()


def test_review_lens_reserves_habits_only_with_current_consent(
    research_root, tmp_path, typed_fixture, monkeypatch
):
    root = tmp_path / "runtime"
    typed_fixture(research_root, ArtifactStore(root))
    app = create_app(Settings(data_root=root), credential_store=InMemoryCredentialStore())
    with TestClient(app) as client:
        repository = app.state.settings_repository
        preferences = repository.get_assistant_preferences()
        for enabled, revision, expected in [
            (False, ASSISTANT_CONSENT_REVISION, False),
            (True, ASSISTANT_CONSENT_REVISION - 1, False),
            (True, ASSISTANT_CONSENT_REVISION, True),
        ]:
            selected = preferences.model_copy(
                update={"enabled": enabled, "accepted_consent_revision": revision}
            )
            monkeypatch.setattr(
                repository, "get_assistant_preferences", lambda current=selected: current
            )
            for view in ("review", "account-analysis?account=A", "account-analysis?account=B"):
                response = client.get(f"/v1/dashboard/lens/{view}")
                assert response.status_code == 200
                assert response.json().get("reviewHabitsConsented", False) is expected
        assert (
            "reviewHabitsConsented"
            not in client.get("/v1/dashboard/lens/account-analysis?account=C").json()
        )


def test_review_lens_counts_observing_decisions_before_keeping_the_latest(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    previous = store.immutable_snapshots.latest()
    assert previous is not None
    decision = {"name": "Synthetic", "side": "buy", "kind": "B", "amount_gbp": 100.0}
    scored = {
        **decision,
        "date": "2026-10-01",
        "ticker": "OLD",
        "observed_days": 24,
        "return_to_date": 0.05,
        "effect_to_date_gbp": 5.0,
    }
    # Twelve decisions from the day before, none with a close after it yet.
    waiting = [
        {**decision, "date": "2026-11-03", "ticker": f"T{index:02d}", "observed_days": 0}
        for index in range(12)
    ]
    decisions = store.immutable_artifacts.put_json(
        key="account/decisions.json",
        payload={
            "schema_version": 1,
            "accounts": {"A": {"status": "available", "decisions": [scored, *waiting]}},
        },
        kind="account_decisions",
        producer_version="test",
    )
    current = store.immutable_snapshots.publish(
        scope="live",
        source="test",
        artifacts=[*previous.manifest.artifacts, decisions],
    )
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
        )
    )

    with TestClient(app) as client:
        index = client.get("/v1/dashboard/lens/review").json()["decisionReviews"]["A"]
        account = client.get("/v1/dashboard/lens/account-analysis?account=A").json()
        pinned = client.get(
            "/v1/dashboard/lens/review",
            params={"run_id": previous.manifest.run_id, "detail": "summary"},
        )
        assert pinned.status_code == 200 and pinned.json()["runId"] == previous.manifest.run_id
        assert not pinned.json().get("decisionReviews", {}).get("A", {}).get("decisions")
        chosen = client.get(
            "/v1/dashboard/lens/account-analysis",
            params={"account": "A", "run_id": current.manifest.run_id, "detail": "summary"},
        )
        assert chosen.json()["selectedAccountDecisions"] == account["selectedAccountDecisions"]
        assert (
            client.get("/v1/dashboard/lens/review?run_id=absent&detail=summary").status_code == 404
        )

    # The review carries every decision for its timeline and counts those still observing.
    assert index["observingCount"] == 12
    assert [row["ticker"] for row in index["decisions"]] == [
        "OLD",
        *[f"T{index:02d}" for index in range(12)],
    ]
    # The account page reads the whole review, so it has no count to add.
    assert len(account["selectedAccountDecisions"]["decisions"]) == 13
    assert "observingCount" not in account["selectedAccountDecisions"]


def test_research_price_series_is_scoped_and_bounded(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    manifest = typed_fixture(research_root, store)
    marker_artifact = manifest.artifacts[0].model_copy(
        update={
            "key": "account/trade_markers.json",
            "sha256": "trade-marker-fixture",
        }
    )
    manifest = manifest.model_copy(update={"artifacts": [*manifest.artifacts, marker_artifact]})
    ledger = ResearchLedger(store, WatchlistStore(tmp_path / "watchlist.json"))
    raw = {
        "as_of": "2026-08-11",
        "rows": [
            {
                "ticker": "BE",
                "currency": "USD",
                "price_series": [
                    {
                        "date": f"2026-08-{day:02d}",
                        "open": float(day),
                        "high": float(day + 1),
                        "low": float(day - 1),
                        "close": float(day) + 0.5,
                        "volume": 1_000 * day,
                        "sma20": None,
                        "sma50": None,
                        "sma200": None,
                    }
                    for day in range(1, 6)
                ],
            },
            {
                "ticker": "NVDA",
                "currency": "USD",
                "price_series": [],
            },
        ],
    }
    markers = {
        "rows": [
            {
                "ticker": "BE",
                "date": "2026-08-04",
                "kind": "B",
                "accounts": ["invest"],
                "buy_orders": 1,
                "sell_orders": 0,
                "buy_quantity": 2,
                "sell_quantity": 0,
                "buy_average_price": 4.25,
                "sell_average_price": None,
            },
            {
                "ticker": "BE",
                "date": "2026-08-01",
                "kind": "S",
                "accounts": ["isa"],
                "buy_orders": 0,
                "sell_orders": 1,
                "buy_quantity": 0,
                "sell_quantity": 1,
                "buy_average_price": None,
                "sell_average_price": 1.25,
            },
        ]
    }
    monkeypatch.setattr(
        ledger,
        "_read_optional",
        lambda _manifest, key: markers if key == "account/trade_markers.json" else raw,
    )

    result = ledger.price_series("be", manifest, limit=2)

    assert result.ticker == "BE"
    assert result.available_sessions == 5
    assert [point.date for point in result.points] == [
        "2026-08-04",
        "2026-08-05",
    ]
    assert [(marker.date, marker.kind) for marker in result.trade_markers] == [("2026-08-04", "B")]


def _write_verified_manifest(
    root: Path,
    backup_id: str,
    created_at: datetime,
    verified_at: datetime,
    *,
    encoding: str = "sealed",
    write_record: bool = True,
) -> Path:
    import hashlib

    snapshots = root / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    manifest = _synthetic_verified_manifest(backup_id, created_at, verified_at, encoding=encoding)
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    manifest_path = snapshots / f"{backup_id}.json"
    manifest_path.write_bytes(raw)
    if write_record:
        verifications = root / "verifications"
        verifications.mkdir(parents=True, exist_ok=True)
        record = {
            "schemaVersion": 1,
            "id": backup_id,
            "createdAt": created_at.isoformat(),
            "verifiedAt": verified_at.isoformat(),
            "manifestSha256": hashlib.sha256(raw).hexdigest(),
            "manifestBytes": len(raw),
        }
        (verifications / f"{backup_id}.json").write_text(
            json.dumps(record, sort_keys=True, separators=(",", ":"))
        )
    return manifest_path


def test_backup_freshness_age_and_running_boundaries(tmp_path):
    now = datetime(2026, 12, 2, 15, tzinfo=UTC)
    path = tmp_path / "background-status.json"
    assert backup_freshness(tmp_path, now).status == "unknown"
    for index, (age, state, started, expected) in enumerate(
        [
            (timedelta(hours=24), "succeeded", timedelta(minutes=1), "fresh"),
            (timedelta(hours=24, seconds=1), "failed", timedelta(minutes=1), "stale"),
            (timedelta(days=2), "running", timedelta(minutes=59), "running"),
            (timedelta(days=2), "running", timedelta(hours=1), "stale"),
        ]
    ):
        case_root = tmp_path / f"verified-{index}"
        case_root.mkdir()
        created = now - age
        backup_id = created.strftime("%Y%m%dT%H%M%SZ") + f"-aaaa0000000{index}"
        manifest_path = _write_verified_manifest(
            case_root, backup_id, created, now - timedelta(minutes=1)
        )
        (case_root / "background-status.json").write_text(
            json.dumps(
                {
                    "status": state,
                    "lastBackupId": backup_id,
                    "lastBackup": {"id": backup_id, "createdAt": created.isoformat()},
                    "lastSuccessAt": (now - timedelta(minutes=1)).isoformat(),
                    "startedAt": (now - started).isoformat(),
                    "error": "synthetic backup error",
                }
            )
        )
        result = backup_freshness(case_root, now)
        assert result.status == expected
        assert result.age_seconds == age.total_seconds()
        assert result.last_error == "synthetic backup error"
        if expected == "fresh":
            original = manifest_path.read_bytes()
            tampered = original.replace(
                b'"sha256":"' + b"0" * 64 + b'"', b'"sha256":"1' + b"0" * 63 + b'"', 1
            )
            assert len(tampered) == len(original) and tampered != original
            manifest_path.write_bytes(tampered)
            assert backup_freshness(case_root, now).status == "unknown"
            manifest_path.write_bytes(original)
            assert backup_freshness(case_root, now).status == "fresh"

    # Conservative handling of legacy 1.97.2 records without a manifest hash:
    # never certify "fresh", while preserving overdue (>24h) "stale" and "running".
    for age, state, started, expected in [
        (timedelta(hours=24), "succeeded", timedelta(minutes=1), "unknown"),
        (timedelta(hours=24, seconds=1), "failed", timedelta(minutes=1), "stale"),
        (timedelta(days=2), "running", timedelta(minutes=59), "running"),
        (timedelta(days=2), "running", timedelta(hours=1), "stale"),
    ]:
        path.write_text(
            json.dumps(
                {
                    "status": state,
                    "lastBackup": {"createdAt": (now - age).isoformat()},
                    "lastSuccessAt": (now - timedelta(minutes=1)).isoformat(),
                    "startedAt": (now - started).isoformat(),
                    "error": "synthetic backup error",
                }
            )
        )
        result = backup_freshness(tmp_path, now)
        assert result.status == expected
        assert result.last_error == "synthetic backup error"
        if expected == "unknown":
            assert result.age_seconds is None
        else:
            assert result.age_seconds == age.total_seconds()


def _synthetic_verified_manifest(
    backup_id: str,
    created_at: datetime,
    verified_at: datetime,
    *,
    encoding: str = "sealed",
) -> dict:
    return {
        "schemaVersion": 1,
        "artifactEncoding": encoding,
        "id": backup_id,
        "createdAt": created_at.isoformat(),
        "sourceState": "/synthetic/state",
        "label": "manual",
        "files": {
            "trading_max.db": {
                "sha256": "0" * 64,
                "size": 1024,
                "mode": 384,
                "sqlite": True,
            }
        },
        "verification": {
            "files": 1,
            "logicalBytes": 1024,
            "snapshotRunId": "synthetic-run",
            "verifiedAt": verified_at.isoformat(),
        },
    }


@pytest.mark.parametrize(
    ("case", "status_payload", "repo_setup", "expected"),
    [
        (
            "same-checkpoint-single-timeout",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                    "verifiedAt": "2026-12-03T12:05:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 1,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T13:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "none",
            "fresh",
        ),
        (
            "same-checkpoint-twice",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                    "verifiedAt": "2026-12-03T12:05:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "none",
            "stalled",
        ),
        (
            "different-checkpoints-active-retry-still-stalled",
            {
                "status": "running",
                "startedAt": "2026-12-03T14:55:00+00:00",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "budgetDeferral": {"checkpointId": "20261203T133000Z-bbbb00000002", "count": 1},
                "timeBudgetRuns": {
                    "count": 3,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:30:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "none",
            "stalled",
        ),
        (
            "no-prior-backup-two-timeouts",
            {
                "status": "deferred",
                "reason": "time-budget",
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": None,
                    "sinceBackupId": None,
                    "sinceCreatedAt": None,
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "none",
            "stalled",
        ),
        (
            "damaged-manifest-retry-keeps-stalled",
            {
                "status": "deferred",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "retryingCheckpoints": {
                    "20261203T130000Z-cccc00000003": "published checkpoint manifest unavailable: 'createdAt'"
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "published checkpoint manifest unavailable: 'createdAt'",
            },
            "corrupt-manifest",
            "stalled",
        ),
        (
            "unverified-manifest-without-verification-keeps-stalled",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "unverified-manifest",
            "stalled",
        ),
        (
            "symlink-manifest-keeps-stalled",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "symlink-manifest",
            "stalled",
        ),
        (
            "unreconciled-published-checkpoint-keeps-stalled",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "unreconciled-checkpoint",
            "stalled",
        ),
        (
            "older-verified-manifest-keeps-stalled",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "older-verified-manifest",
            "stalled",
        ),
        (
            "direct-manual-publish-clears-stalled",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "newer-verified-manifest",
            "fresh",
        ),
        (
            "deployment-yield-after-one-timeout-stays-fresh",
            {
                "status": "deferred",
                "reason": "deployment-active",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 1,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T13:00:00+00:00",
                },
                "lastError": "backup yielded to deployment; checkpoint retained",
            },
            "none",
            "fresh",
        ),
        (
            "deployment-yield-after-two-timeouts-keeps-stalled",
            {
                "status": "deferred",
                "reason": "interrupted",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup yielded to deployment; checkpoint retained",
            },
            "none",
            "stalled",
        ),
        (
            "unhashed-1.97.2-newer-manifest-keeps-stalled",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "unhashed-1972-manifest",
            "stalled",
        ),
        (
            "one-hex-char-tampered-newer-manifest-keeps-stalled",
            {
                "status": "deferred",
                "reason": "time-budget",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded",
            },
            "one-hex-tampered-manifest",
            "stalled",
        ),
        (
            "rollback-1.97.2-pure-status-file",
            {
                "status": "deferred",
                "phase": "resume-pending",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "error": "backup time budget exceeded; inspect progress before retrying",
                "lastError": "backup time budget exceeded; inspect progress before retrying",
            },
            "legacy-no-verifications",
            "unknown",
        ),
        (
            "rollback-1.97.2-succeeded-leaves-stale-streak",
            {
                "status": "succeeded",
                "lastBackupId": "20261203T143000Z-dddd00000004",
                "lastBackup": {
                    "id": "20261203T143000Z-dddd00000004",
                    "createdAt": "2026-12-03T14:30:00+00:00",
                    "verifiedAt": "2026-12-03T14:35:00+00:00",
                },
                "lastSuccessAt": "2026-12-03T14:35:00+00:00",
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
            },
            "legacy-no-verifications",
            "unknown",
        ),
        (
            "rollback-1.97.2-failed-leaves-stale-streak",
            {
                "status": "failed",
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "error": "OSError: synthetic",
            },
            "legacy-no-verifications",
            "unknown",
        ),
        (
            "rollback-1.97.2-deferred-without-newer-manifest",
            {
                "status": "deferred",
                "reason": None,
                "lastBackupId": "20261203T120000Z-aaaa00000001",
                "lastBackup": {
                    "id": "20261203T120000Z-aaaa00000001",
                    "createdAt": "2026-12-03T12:00:00+00:00",
                },
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceBackupId": "20261203T120000Z-aaaa00000001",
                    "sinceCreatedAt": "2026-12-03T12:00:00+00:00",
                    "lastEndedAt": "2026-12-03T14:00:00+00:00",
                },
                "lastError": "backup time budget exceeded; inspect progress before retrying",
            },
            "legacy-no-verifications",
            "stalled",
        ),
    ],
)
def test_backup_freshness_stalled_table(tmp_path, case, status_payload, repo_setup, expected):
    now = datetime(2026, 12, 3, 15, tzinfo=UTC)
    (tmp_path / "background-status.json").write_text(json.dumps(status_payload))
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    baseline_id = "20261203T120000Z-aaaa00000001"
    if (
        repo_setup != "legacy-no-verifications"
        and status_payload.get("lastBackupId") == baseline_id
    ):
        _write_verified_manifest(
            tmp_path,
            baseline_id,
            datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
            datetime(2026, 12, 3, 12, 5, tzinfo=UTC),
        )
    newer_id = "20261203T133000Z-cccc00000003"
    older_id = "20261203T110000Z-000000000001"
    if repo_setup == "corrupt-manifest":
        (snapshots / f"{newer_id}.json").write_text("{}")
    elif repo_setup == "unverified-manifest":
        broken = _synthetic_verified_manifest(
            newer_id, now - timedelta(minutes=90), now - timedelta(minutes=80)
        )
        broken.pop("verification")
        (snapshots / f"{newer_id}.json").write_text(json.dumps(broken))
    elif repo_setup == "unhashed-1972-manifest":
        _write_verified_manifest(
            tmp_path,
            newer_id,
            now - timedelta(minutes=90),
            now - timedelta(minutes=80),
            encoding="physical",
            write_record=False,
        )
    elif repo_setup == "one-hex-tampered-manifest":
        manifest_path = _write_verified_manifest(
            tmp_path,
            newer_id,
            now - timedelta(minutes=90),
            now - timedelta(minutes=80),
            encoding="physical",
        )
        raw = manifest_path.read_bytes()
        tampered = raw.replace(
            b'"sha256":"' + b"0" * 64 + b'"',
            b'"sha256":"1' + b"0" * 63 + b'"',
            1,
        )
        assert len(tampered) == len(raw) and tampered != raw
        manifest_path.write_bytes(tampered)
    elif repo_setup == "symlink-manifest":
        import hashlib

        target = tmp_path / "external-manifest.json"
        raw = json.dumps(
            _synthetic_verified_manifest(
                newer_id, now - timedelta(minutes=90), now - timedelta(minutes=80)
            ),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        target.write_bytes(raw)
        (snapshots / f"{newer_id}.json").symlink_to(target)
        verifications = tmp_path / "verifications"
        verifications.mkdir(parents=True, exist_ok=True)
        (verifications / f"{newer_id}.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "id": newer_id,
                    "createdAt": (now - timedelta(minutes=90)).isoformat(),
                    "verifiedAt": (now - timedelta(minutes=80)).isoformat(),
                    "manifestSha256": hashlib.sha256(raw).hexdigest(),
                    "manifestBytes": len(raw),
                }
            )
        )
    elif repo_setup == "unreconciled-checkpoint":
        from trading_max.physical_recovery import CHECKPOINT_RECEIPT
        from trading_max.recovery_checkpoint import FORMAT

        _write_verified_manifest(
            tmp_path, newer_id, now - timedelta(minutes=90), now - timedelta(minutes=80)
        )
        cp_dir = tmp_path / "checkpoints" / newer_id
        (cp_dir / "state").mkdir(parents=True)
        (cp_dir / CHECKPOINT_RECEIPT).write_text(
            json.dumps(
                {
                    "format": FORMAT,
                    "id": newer_id,
                    "archived": False,
                    "sourceState": "/synthetic/state",
                    "createdAt": (now - timedelta(minutes=90)).isoformat(),
                }
            )
        )
    elif repo_setup == "older-verified-manifest":
        _write_verified_manifest(
            tmp_path, older_id, now - timedelta(hours=4), now - timedelta(minutes=5)
        )
    elif repo_setup == "newer-verified-manifest":
        _write_verified_manifest(
            tmp_path,
            newer_id,
            now - timedelta(minutes=90),
            now - timedelta(minutes=80),
            encoding="physical",
        )

    result = backup_freshness(tmp_path, now)
    assert result is not None, case
    assert result.status == expected, case
    if "lastError" in status_payload:
        assert result.last_error == status_payload["lastError"]


def test_backup_freshness_malformed_time_budget_runs_degrades_safely(tmp_path):
    now = datetime(2026, 12, 3, 15, tzinfo=UTC)
    path = tmp_path / "background-status.json"
    backup_id = "20261203T120000Z-aaaa00000001"
    _write_verified_manifest(
        tmp_path, backup_id, now - timedelta(hours=1), now - timedelta(minutes=55)
    )
    for malformed, expected in (
        ("not-a-dict", "fresh"),
        (
            {
                "count": True,
                "sinceBackupId": backup_id,
                "sinceCreatedAt": (now - timedelta(hours=1)).isoformat(),
            },
            "fresh",
        ),
        (
            {
                "count": 0,
                "sinceBackupId": backup_id,
                "sinceCreatedAt": (now - timedelta(hours=1)).isoformat(),
            },
            "fresh",
        ),
        ({"count": 2, "sinceBackupId": backup_id, "sinceCreatedAt": None}, "fresh"),
        (
            {
                "count": 2,
                "sinceBackupId": "../escape",
                "sinceCreatedAt": (now - timedelta(hours=1)).isoformat(),
            },
            "unknown",
        ),
        (
            {
                "count": 2,
                "sinceBackupId": "00010101T000000Z-aaaa00000001",
                "sinceCreatedAt": (now - timedelta(hours=1)).isoformat(),
            },
            "unknown",
        ),
        (
            {"count": 2, "sinceBackupId": backup_id, "sinceCreatedAt": "2026-12-03T12:00:00"},
            "unknown",
        ),
        (
            {
                "count": 2,
                "sinceBackupId": backup_id,
                "sinceCreatedAt": "0001-01-01T00:00:00+00:00",
            },
            "unknown",
        ),
        (
            {
                "count": 2,
                "sinceBackupId": backup_id,
                "sinceCreatedAt": "0001-01-01T00:00:00+01:00",
            },
            "unknown",
        ),
        (
            {
                "count": 2,
                "sinceBackupId": backup_id,
                "sinceCreatedAt": "9999-12-31T23:59:59+00:00",
            },
            "unknown",
        ),
        (
            {
                "count": 2,
                "sinceBackupId": backup_id,
                "sinceCreatedAt": "9999-12-31T23:59:59-01:00",
            },
            "unknown",
        ),
        (
            {
                "count": 2,
                "sinceBackupId": backup_id,
                "sinceCreatedAt": (now - timedelta(hours=1)).isoformat(),
                "lastEndedAt": "not-a-date",
            },
            "unknown",
        ),
    ):
        path.write_text(
            json.dumps(
                {
                    "status": "deferred",
                    "lastBackupId": backup_id,
                    "lastBackup": {
                        "id": backup_id,
                        "createdAt": (now - timedelta(hours=1)).isoformat(),
                    },
                    "timeBudgetRuns": malformed,
                }
            )
        )
        assert backup_freshness(tmp_path, now).status == expected


def test_backup_freshness_stalled_after_post_manifest_interruption_corrupt_manifest_and_manual_archive(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
):
    import sqlite3

    from trading_max import background_backup
    from trading_max import physical_recovery as physical
    from trading_max import recovery_checkpoint as checkpoints
    from trading_max.backup_repository import BackupRepository
    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

    def build_state(root: Path, *, extra: int) -> None:
        root.mkdir()
        with sqlite3.connect(root / "trading_max.db") as db:
            db.execute("CREATE TABLE values_table(value INTEGER)")
            db.execute("INSERT INTO values_table VALUES (1)")
        store = ContentAddressedArtifactStore(root / "artifacts", storage_mode="chunked")
        item = store.put_json(key="small.json", payload={"value": 1})
        SnapshotStore(root, artifacts=store).publish(
            scope="accounts", source="synthetic", artifacts=[item]
        )
        for index in range(extra):
            (root / f"fixture-{index}.txt").write_text(f"synthetic-{index}")

    # Scenario A: 277-file checkpoint interrupted after atomic manifest publish and
    # before archive receipt write, then exhausting budget twice during reconciliation.
    state_a = tmp_path / "state-a"
    build_state(state_a, extra=272)
    repo_a = BackupRepository(tmp_path / "repo-a")
    captured_a = checkpoints.checkpoint(repo_a, state_a)
    assert captured_a["files"] >= 277
    receipt_a = Path(captured_a["checkpoint"])
    write = physical.atomic_json

    def interrupt_receipt(target, data):
        if target == receipt_a:
            raise InterruptedError("synthetic interruption after manifest publish")
        return write(target, data)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "atomic_json", interrupt_receipt)
        assert background_backup.run_background(repo_a, state_a)["status"] == "deferred"
    assert repo_a.manifest_path(captured_a["id"]).is_file()
    assert not json.loads(receipt_a.read_bytes()).get("archived")

    clock = [0.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])
    for step, limit in enumerate((1800.0, 3600.0), 1):
        clock[0] = float(step * 20_000)

        def exceed_verify(details, budget=limit):
            if details["phase"] == "verifying-physical-bytes":
                clock[0] += budget + 1.0

        repo_a.progress = exceed_verify
        deferred = background_backup.run_background(repo_a, state_a, max_seconds=1800)
        assert deferred["status"] == "deferred"
        assert deferred["reason"] == "time-budget"
        assert deferred["budgetSeconds"] == limit
        assert deferred["budgetDeferral"]["checkpointId"] == captured_a["id"]
        assert deferred["budgetDeferral"]["count"] == step
        assert deferred["timeBudgetRuns"]["count"] == step

    now = datetime.now(UTC)
    freshness_a = backup_freshness(repo_a.root, now)
    assert freshness_a is not None
    assert freshness_a.status == "stalled"
    assert freshness_a.last_error == "backup time budget exceeded"

    # Real manual archive_checkpoint reconciles the published point and clears stalled.
    repo_a.progress = None
    assert physical.archive_checkpoint(repo_a, captured_a["id"])["archiveStatus"] == "verified"
    assert backup_freshness(repo_a.root, now).status == "fresh"

    # Scenario B: healthy prior recovery point + corrupt {} manifest does NOT clear stalled,
    # repeated background retries and a newer checkpoint's first timeout keep stalled across /ready,
    # and a newer verified recovery point (B succeeding or manual create) clears it immediately.
    state_b = tmp_path / "state-b"
    build_state(state_b, extra=260)
    repo_b = BackupRepository(tmp_path / "repo-b")
    assert background_backup.run_background(repo_b, state_b)["status"] == "succeeded"
    captured_b = checkpoints.checkpoint(repo_b, state_b)

    for step, limit in enumerate((1800.0, 3600.0), 1):
        clock[0] = float(100_000 + step * 20_000)

        def exceed_archival(details, budget=limit):
            if details["phase"] == "verifying-physical-bytes":
                clock[0] += budget + 1.0

        repo_b.progress = exceed_archival
        deferred_b = background_backup.run_background(repo_b, state_b, max_seconds=1800)
        assert deferred_b["budgetDeferral"]["count"] == step
        assert deferred_b["timeBudgetRuns"]["count"] == step

    assert backup_freshness(repo_b.root, now).status == "stalled"
    corrupt_manifest = repo_b.manifest_path(captured_b["id"])
    corrupt_manifest.write_text("{}")
    assert backup_freshness(repo_b.root, now).status == "stalled"

    runtime_b = tmp_path / "runtime-b"
    typed_fixture(research_root, ArtifactStore(runtime_b))
    _fixture_watchlist(runtime_b)
    app_b = create_app(
        Settings(
            data_root=runtime_b,
            api_token="secret",
            embedded_worker=True,
            backup_repository=repo_b.root,
        ),
        credential_store=InMemoryCredentialStore(),
    )

    repo_b.progress = None
    with TestClient(app_b) as client:
        # Two consecutive real background retries while the damaged {} manifest remains
        # must keep status stalled and expose the current manifest failure, never fresh.
        for retry_index in range(2):
            clock[0] = float(160_000 + retry_index * 1000)
            retrying = background_backup.run_background(repo_b, state_b, max_seconds=1800)
            assert retrying["status"] == "deferred"
            assert captured_b["id"] in retrying["retryingCheckpoints"]
            assert retrying["timeBudgetRuns"]["count"] == 2
            assert "published checkpoint manifest unavailable" in retrying["lastError"]
            freshness_b = backup_freshness(repo_b.root, now)
            assert freshness_b is not None
            assert freshness_b.status == "stalled"
            assert freshness_b.age_seconds is not None and freshness_b.age_seconds < 3600
            assert freshness_b.last_error == retrying["lastError"]
            ready = client.get("/ready")
            assert ready.status_code == 200
            assert ready.json()["status"] == "ready"
            assert ready.json()["backupFreshness"]["status"] == "stalled"
            assert ready.json()["backupFreshness"]["lastError"] == retrying["lastError"]
            assert ready.json()["backupFreshness"]["ageSeconds"] < 3600

        # A newer deployment checkpoint timing out once must NOT wipe out the stalled alert.
        captured_c = checkpoints.checkpoint(repo_b, state_b, label="deployment")
        clock[0] = 180_000.0

        def exceed_new_checkpoint(details):
            if details["phase"] == "verifying-physical-bytes":
                clock[0] += 1801.0

        repo_b.progress = exceed_new_checkpoint
        new_timeout = background_backup.run_background(repo_b, state_b, max_seconds=1800)
        assert new_timeout["budgetDeferral"]["checkpointId"] == captured_c["id"]
        assert new_timeout["budgetDeferral"]["count"] == 1
        assert new_timeout["timeBudgetRuns"]["count"] == 3
        still_stalled = client.get("/ready")
        assert still_stalled.status_code == 200
        assert still_stalled.json()["status"] == "ready"
        assert still_stalled.json()["backupFreshness"]["status"] == "stalled"

        # When the newer checkpoint C succeeds, /ready immediately clears stalled even while
        # the older checkpoint B remains in retryingCheckpoints with its damaged manifest.
        repo_b.progress = None
        clock[0] = 200_000.0
        mixed = background_backup.run_background(repo_b, state_b, max_seconds=1800)
        assert mixed["status"] == "deferred"
        assert mixed["lastBackupId"] == captured_c["id"]
        assert captured_b["id"] in mixed["retryingCheckpoints"]
        assert mixed["timeBudgetRuns"] is None
        cleared_by_c = client.get("/ready")
        assert cleared_by_c.status_code == 200
        assert cleared_by_c.json()["status"] == "ready"
        assert cleared_by_c.json()["backupFreshness"]["status"] == "fresh"

        # Repairing B, stalling a new checkpoint D twice, and publishing directly with create()
        # clears stalled immediately without waiting for another background run.
        corrupt_manifest.unlink()
        assert physical.archive_checkpoint(repo_b, captured_b["id"])["archiveStatus"] == "verified"
        checkpoints.checkpoint(repo_b, state_b)
        for step, limit in enumerate((1800.0, 3600.0), 1):
            clock[0] = float(220_000 + step * 20_000)

            def exceed_d(details, budget=limit):
                if details["phase"] == "verifying-physical-bytes":
                    clock[0] += budget + 1.0

            repo_b.progress = exceed_d
            background_backup.run_background(repo_b, state_b, max_seconds=1800)
        assert client.get("/ready").json()["backupFreshness"]["status"] == "stalled"

        repo_b.progress = None
        repo_b.create(state_b, artifact_encoding="physical")
        cleared_manual = client.get("/ready")
        assert cleared_manual.status_code == 200
        assert cleared_manual.json()["status"] == "ready"
        assert cleared_manual.json()["backupFreshness"]["status"] == "fresh"


def test_ready_rejects_damaged_catalog_and_large_plain_manifests_via_http(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    import sqlite3

    from trading_max import background_backup
    from trading_max import pack_maintenance as packs
    from trading_max import recovery_checkpoint as checkpoints
    from trading_max.backup_repository import BackupRepository
    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

    def build_state(root: Path, *, extra: int) -> None:
        root.mkdir()
        with sqlite3.connect(root / "trading_max.db") as db:
            db.execute("CREATE TABLE values_table(value INTEGER)")
            db.execute("INSERT INTO values_table VALUES (1)")
        store = ContentAddressedArtifactStore(root / "artifacts", storage_mode="chunked")
        item = store.put_json(key="small.json", payload={"value": 1})
        SnapshotStore(root, artifacts=store).publish(
            scope="accounts", source="synthetic", artifacts=[item]
        )
        for index in range(extra):
            (root / f"fixture-{index}.txt").write_text(f"synthetic-{index}")

    clock = [100.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])

    def stall_repo(repo: BackupRepository, state: Path) -> bytes:
        assert (
            background_backup.run_background(repo, state, max_seconds=1800)["status"] == "succeeded"
        )
        checkpoints.checkpoint(repo, state)
        for limit in (1800.0, 3600.0):
            clock[0] += 20_000.0

            def exceed(details, budget=limit):
                if details["phase"] == "verifying-physical-bytes":
                    clock[0] += budget + 1.0

            repo.progress = exceed
            deferred = background_backup.run_background(repo, state, max_seconds=1800)
            assert deferred["reason"] == "time-budget"
        repo.progress = None
        return (repo.root / "background-status.json").read_bytes()

    def ready_client(name: str, repo_root: Path) -> TestClient:
        runtime = tmp_path / f"runtime-{name}"
        typed_fixture(research_root, ArtifactStore(runtime))
        _fixture_watchlist(runtime)
        app = create_app(
            Settings(
                data_root=runtime,
                api_token="secret",
                embedded_worker=True,
                backup_repository=repo_root,
            ),
            credential_store=InMemoryCredentialStore(),
        )
        return TestClient(app)

    # 1. Catalog descriptor checksum tampered by one char must fail official reader and keep stalled.
    state_cat = tmp_path / "state-cat"
    build_state(state_cat, extra=260)
    repo_cat = BackupRepository(tmp_path / "repo-cat")
    packs.enable(repo_cat.root)
    original_cat_status = stall_repo(repo_cat, state_cat)
    created_cat = repo_cat.create(state_cat, artifact_encoding="sealed")
    cat_path = repo_cat.manifest_path(created_cat["id"])
    cat_raw = cat_path.read_bytes()
    descriptor = json.loads(cat_raw)
    assert descriptor["$format"] == "trading-max-backup-catalog-v1"
    assert repo_cat.verify(created_cat["id"])["files"] == created_cat["files"]

    with ready_client("cat", repo_cat.root) as client:
        ok = client.get("/ready")
        assert ok.status_code == 200
        assert ok.json()["status"] == "ready"
        assert ok.json()["backupFreshness"]["status"] == "fresh"

        bad_sha = ("0" if descriptor["sha256"][0] != "0" else "1") + descriptor["sha256"][1:]
        cat_path.write_text(json.dumps({**descriptor, "sha256": bad_sha}))
        with pytest.raises(ValueError, match="backup manifest catalog checksum mismatch"):
            repo_cat.read_manifest(created_cat["id"])
        with pytest.raises(ValueError, match="backup manifest catalog checksum mismatch"):
            repo_cat.verify(created_cat["id"])
        assert (repo_cat.root / "background-status.json").read_bytes() == original_cat_status

        damaged = client.get("/ready")
        assert damaged.status_code == 200
        assert damaged.json()["status"] == "ready"
        assert damaged.json()["backupFreshness"]["status"] == "stalled"

        cat_path.write_bytes(cat_raw)
        assert client.get("/ready").json()["backupFreshness"]["status"] == "fresh"

    # 2. Large (> 2 MiB) plain manifest with one corrupted mid-file byte must keep stalled.
    state_large = tmp_path / "state-large"
    build_state(state_large, extra=260)
    repo_large = BackupRepository(tmp_path / "repo-large")
    original_large_status = stall_repo(repo_large, state_large)
    nested = state_large / "deep" / ("segment-" + "a" * 60) / ("segment-" + "b" * 60)
    nested.mkdir(parents=True)
    for index in range(9_000):
        (nested / f"synthetic-fixture-entry-{index:05d}.txt").write_text("x")
    created_large = repo_large.create(state_large, artifact_encoding="physical")
    large_path = repo_large.manifest_path(created_large["id"])
    large_raw = large_path.read_bytes()
    assert len(large_raw) > 2 * 1024 * 1024
    assert repo_large.verify(created_large["id"])["files"] == created_large["files"]

    with ready_client("large", repo_large.root) as client:
        ok = client.get("/ready")
        assert ok.status_code == 200
        assert ok.json()["status"] == "ready"
        assert ok.json()["backupFreshness"]["status"] == "fresh"

        corrupted = bytearray(large_raw)
        corrupted[len(corrupted) // 2] = 0x00
        large_path.write_bytes(bytes(corrupted))
        with pytest.raises(json.JSONDecodeError):
            repo_large.read_manifest(created_large["id"])
        with pytest.raises(json.JSONDecodeError):
            repo_large.verify(created_large["id"])
        assert (repo_large.root / "background-status.json").read_bytes() == original_large_status

        damaged = client.get("/ready")
        assert damaged.status_code == 200
        assert damaged.json()["status"] == "ready"
        assert damaged.json()["backupFreshness"]["status"] == "stalled"

        # Flipping one hex character in a file entry's sha256 keeps JSON structure,
        # file count, sizes, logicalBytes, and total manifest bytes identical, yet
        # breaks repo.verify() and must keep /ready stalled until original bytes return.
        parsed_large = json.loads(large_raw)
        target_name = next(name for name in parsed_large["files"] if name.startswith("deep/"))
        original_sha = parsed_large["files"][target_name]["sha256"]
        flipped_sha = ("0" if original_sha[0] != "0" else "1") + original_sha[1:]
        flipped_raw = large_raw.replace(
            original_sha.encode("ascii"), flipped_sha.encode("ascii"), 1
        )
        assert len(flipped_raw) == len(large_raw)
        assert flipped_raw != large_raw
        flipped_parsed = json.loads(flipped_raw)
        assert len(flipped_parsed["files"]) == len(parsed_large["files"])
        assert (
            flipped_parsed["verification"]["logicalBytes"]
            == parsed_large["verification"]["logicalBytes"]
        )
        large_path.write_bytes(flipped_raw)
        with pytest.raises(FileNotFoundError):
            repo_large.verify(created_large["id"])
        assert (repo_large.root / "background-status.json").read_bytes() == original_large_status

        hex_flipped = client.get("/ready")
        assert hex_flipped.status_code == 200
        assert hex_flipped.json()["status"] == "ready"
        assert hex_flipped.json()["backupFreshness"]["status"] == "stalled"

        large_path.write_bytes(large_raw)
        assert repo_large.verify(created_large["id"])["files"] == created_large["files"]
        assert (repo_large.root / "background-status.json").read_bytes() == original_large_status
        restored = client.get("/ready")
        assert restored.status_code == 200
        assert restored.json()["status"] == "ready"
        assert restored.json()["backupFreshness"]["status"] == "fresh"

        # Without a publish-time verification record (e.g. a 1.97.2 manifest lacking a hash),
        # the recovery point stays readable/verifiable but conservatively cannot clear stalled.
        verification_path = repo_large.verification_path(created_large["id"])
        verification_raw = verification_path.read_bytes()
        verification_path.unlink()
        assert repo_large.verify(created_large["id"])["files"] == created_large["files"]
        legacy_unhashed = client.get("/ready")
        assert legacy_unhashed.status_code == 200
        assert legacy_unhashed.json()["status"] == "ready"
        assert legacy_unhashed.json()["backupFreshness"]["status"] == "stalled"
        verification_path.write_bytes(verification_raw)
        assert client.get("/ready").json()["backupFreshness"]["status"] == "fresh"


def test_ready_single_hex_flip_invalidates_fresh_and_reverts_on_restore_via_http(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    import sqlite3

    from trading_max import background_backup
    from trading_max.backup_repository import BackupRepository
    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as db:
        db.execute("CREATE TABLE values_table(value INTEGER)")
        db.execute("INSERT INTO values_table VALUES (1)")
    store = ContentAddressedArtifactStore(state / "artifacts", storage_mode="chunked")
    item = store.put_json(key="small.json", payload={"value": 1})
    SnapshotStore(state, artifacts=store).publish(
        scope="accounts", source="synthetic", artifacts=[item]
    )
    (state / "fixture.txt").write_text("synthetic")

    # 1. Single healthy recovery point: flipping one hex character in a file digest makes it
    # unverified for the fresh computation too (unknown instead of fresh) until restored.
    repo_single = BackupRepository(tmp_path / "repo-single")
    published = background_backup.run_background(repo_single, state, max_seconds=1800)
    assert published["status"] == "succeeded"
    backup_id = published["lastBackupId"]
    manifest_path = repo_single.manifest_path(backup_id)
    original_raw = manifest_path.read_bytes()
    original_status = (repo_single.root / "background-status.json").read_bytes()

    runtime_single = tmp_path / "runtime-single"
    typed_fixture(research_root, ArtifactStore(runtime_single))
    _fixture_watchlist(runtime_single)
    app_single = create_app(
        Settings(
            data_root=runtime_single,
            api_token="secret",
            embedded_worker=True,
            backup_repository=repo_single.root,
        ),
        credential_store=InMemoryCredentialStore(),
    )

    with TestClient(app_single) as client:
        fresh = client.get("/ready")
        assert fresh.status_code == 200
        assert fresh.json()["status"] == "ready"
        assert fresh.json()["backupFreshness"]["status"] == "fresh"

        parsed = json.loads(original_raw)
        target_sha = parsed["files"]["fixture.txt"]["sha256"]
        flipped_sha = ("0" if target_sha[0] != "0" else "1") + target_sha[1:]
        flipped_raw = original_raw.replace(
            target_sha.encode("ascii"), flipped_sha.encode("ascii"), 1
        )
        assert len(flipped_raw) == len(original_raw) and flipped_raw != original_raw
        manifest_path.write_bytes(flipped_raw)
        with pytest.raises(FileNotFoundError):
            repo_single.verify(backup_id)
        assert (repo_single.root / "background-status.json").read_bytes() == original_status

        tampered = client.get("/ready")
        assert tampered.status_code == 200
        assert tampered.json()["status"] == "ready"
        assert tampered.json()["backupFreshness"]["status"] == "unknown"

        manifest_path.write_bytes(original_raw)
        assert repo_single.verify(backup_id)["files"] == parsed["verification"]["files"]
        restored = client.get("/ready")
        assert restored.status_code == 200
        assert restored.json()["status"] == "ready"
        assert restored.json()["backupFreshness"]["status"] == "fresh"

    # 2. Older (>24h) verified point + newer point: flipping one hex character in the newer
    # manifest falls back to the older verified point and reports stale (never fresh).
    repo_fallback = BackupRepository(tmp_path / "repo-fallback")
    repo_fallback.create(
        state, now=datetime.now(UTC) - timedelta(hours=48), artifact_encoding="physical"
    )
    newer = background_backup.run_background(repo_fallback, state, force=True, max_seconds=1800)
    assert newer["status"] == "succeeded"
    newer_id = newer["lastBackupId"]
    newer_path = repo_fallback.manifest_path(newer_id)
    newer_raw = newer_path.read_bytes()

    runtime_fallback = tmp_path / "runtime-fallback"
    typed_fixture(research_root, ArtifactStore(runtime_fallback))
    _fixture_watchlist(runtime_fallback)
    app_fallback = create_app(
        Settings(
            data_root=runtime_fallback,
            api_token="secret",
            embedded_worker=True,
            backup_repository=repo_fallback.root,
        ),
        credential_store=InMemoryCredentialStore(),
    )

    with TestClient(app_fallback) as client:
        assert client.get("/ready").json()["backupFreshness"]["status"] == "fresh"
        parsed_newer = json.loads(newer_raw)
        target_sha = parsed_newer["files"]["fixture.txt"]["sha256"]
        flipped_sha = ("0" if target_sha[0] != "0" else "1") + target_sha[1:]
        newer_path.write_bytes(
            newer_raw.replace(target_sha.encode("ascii"), flipped_sha.encode("ascii"), 1)
        )
        with pytest.raises(FileNotFoundError):
            repo_fallback.verify(newer_id)
        degraded = client.get("/ready")
        assert degraded.status_code == 200
        assert degraded.json()["status"] == "ready"
        assert degraded.json()["backupFreshness"]["status"] == "stale"
        assert degraded.json()["backupFreshness"]["ageSeconds"] >= 47 * 3600

        newer_path.write_bytes(newer_raw)
        assert client.get("/ready").json()["backupFreshness"]["status"] == "fresh"


def test_ready_bounded_timestamps_and_backup_errors_stay_http_200(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    from services.api.trading_max_api.routes import system as system_routes

    runtime = tmp_path / "runtime"
    typed_fixture(research_root, ArtifactStore(runtime))
    _fixture_watchlist(runtime)
    repository = tmp_path / "backup"
    snapshots = repository / "snapshots"
    snapshots.mkdir(parents=True)
    status_path = repository / "background-status.json"
    now = datetime.now(UTC)
    fresh_iso = (now - timedelta(hours=1)).isoformat()
    valid_id = "20261203T120000Z-aaaa00000001"

    app = create_app(
        Settings(
            data_root=runtime,
            api_token="secret",
            embedded_worker=True,
            backup_repository=repository,
        ),
        credential_store=InMemoryCredentialStore(),
    )

    with TestClient(app) as client:
        status_path.write_text(json.dumps({"status": "idle"}))
        baseline = client.get("/ready")
        assert baseline.status_code == 200
        assert baseline.json()["status"] == "ready"
        assert baseline.json()["backupFreshness"]["status"] == "unknown"

        def assert_ready(expected_backup_status: str) -> None:
            response = client.get("/ready")
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == baseline.json()["status"]
            assert body["latestRunId"] == baseline.json()["latestRunId"]
            assert body["bootstrapError"] is None
            assert body["worker"]["healthy"] is True
            assert body["backupFreshness"]["status"] == expected_backup_status

        # Exact reviewer repro: UTC datetime.min as sinceCreatedAt with count=2 (with and without lastBackup),
        # plus timezone-offset overflows, datetime.max, pre-epoch, naive, and malformed values across all fields.
        out_of_range_payloads = [
            {
                "status": "deferred",
                "timeBudgetRuns": {"count": 2, "sinceCreatedAt": "0001-01-01T00:00:00+00:00"},
            },
            {
                "status": "deferred",
                "lastBackupId": valid_id,
                "lastBackup": {"id": valid_id, "createdAt": fresh_iso},
                "timeBudgetRuns": {
                    "count": 2,
                    "statusBackupId": valid_id,
                    "sinceBackupId": valid_id,
                    "sinceCreatedAt": "0001-01-01T00:00:00+00:00",
                },
            },
            {
                "status": "deferred",
                "timeBudgetRuns": {"count": 2, "sinceCreatedAt": "0001-01-01T00:00:00+01:00"},
            },
            {
                "status": "deferred",
                "timeBudgetRuns": {"count": 2, "sinceCreatedAt": "9999-12-31T23:59:59+00:00"},
            },
            {
                "status": "deferred",
                "timeBudgetRuns": {"count": 2, "sinceCreatedAt": "9999-12-31T23:59:59-01:00"},
            },
            {
                "status": "deferred",
                "lastBackup": {"createdAt": fresh_iso},
                "timeBudgetRuns": {
                    "count": 2,
                    "sinceCreatedAt": fresh_iso,
                    "lastEndedAt": "0001-01-01T00:00:00+01:00",
                },
            },
            {"status": "succeeded", "lastBackup": {"createdAt": "0001-01-01T00:00:00+00:00"}},
            {"status": "succeeded", "lastBackup": {"createdAt": "9999-12-31T23:59:59+00:00"}},
            {
                "status": "succeeded",
                "lastBackup": {"createdAt": fresh_iso, "verifiedAt": "9999-12-31T23:59:59-01:00"},
            },
            {
                "status": "succeeded",
                "lastBackup": {"createdAt": fresh_iso},
                "lastSuccessAt": "1969-12-31T23:59:59+00:00",
            },
            {
                "status": "running",
                "lastBackup": {"createdAt": fresh_iso},
                "startedAt": "0001-01-01T00:00:00+01:00",
            },
            {
                "status": "succeeded",
                "lastBackupId": "00010101T000000Z-aaaa00000001",
                "lastBackup": {"createdAt": fresh_iso},
            },
            {"status": "succeeded", "lastBackup": {"createdAt": "2026-12-03T12:00:00"}},
            {"status": "succeeded", "lastBackup": {"createdAt": "not-a-date"}},
        ]
        for payload in out_of_range_payloads:
            status_path.write_text(json.dumps(payload))
            assert_ready("unknown")

        # Out-of-range or malformed manifest filenames must never crash /ready or clear stalled.
        for bad_name in (
            "00010101T000000Z-aaaa00000001.json",
            "00000101T000000Z-aaaa00000002.json",
            "99991231T235959Z-aaaa00000003.json",
            "20269999T999999Z-aaaa00000004.json",
        ):
            (snapshots / bad_name).write_text("{}")
        status_path.write_text(
            json.dumps(
                {
                    "status": "deferred",
                    "reason": "time-budget",
                    "lastBackup": {"createdAt": fresh_iso},
                    "timeBudgetRuns": {
                        "count": 2,
                        "sinceBackupId": None,
                        "sinceCreatedAt": fresh_iso,
                        "lastEndedAt": now.isoformat(),
                    },
                }
            )
        )
        assert_ready("stalled")

        # Any unexpected exception in backup_stalled is isolated to backupFreshness.
        def boom(*_args, **_kwargs):
            raise OverflowError("synthetic backup scanner failure")

        with monkeypatch.context() as patch:
            patch.setattr(system_routes, "backup_stalled", boom)
            assert_ready("unknown")


def test_unconfigured_llm_does_not_block_data_plane_readiness(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    _fixture_watchlist(tmp_path / "runtime")

    def missing_analysis(self, **kwargs):
        raise FileNotFoundError("analysis not generated")

    def unavailable_analysis(self, **kwargs):
        raise ProviderRuntimeError(
            "provider_not_configured",
            "selected provider is not configured",
        )

    monkeypatch.setattr(TypedAnalysisManager, "latest", missing_analysis)
    monkeypatch.setattr(TypedAnalysisManager, "submit", unavailable_analysis)
    repository = tmp_path / "backup"
    repository.mkdir()
    now = datetime.now(UTC)
    (repository / "background-status.json").write_text(
        json.dumps(
            {
                "status": "failed",
                "lastBackup": {"createdAt": (now - timedelta(days=2)).isoformat()},
                "error": "synthetic backup error",
            }
        )
    )
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
            backup_repository=repository,
        ),
        credential_store=InMemoryCredentialStore(),
    )

    with TestClient(app) as client:
        ready = client.get("/ready")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert ready.json()["bootstrapError"] is None
        freshness = ready.json()["backupFreshness"]
        assert freshness["status"] == "stale"
        assert freshness["ageSeconds"] >= 2 * 86_400
        assert freshness["lastError"] == "synthetic backup error"
        state_path = repository / "background-status.json"

        def check_optional_problem(expected):
            response = client.get("/ready")
            assert response.status_code == 200
            body = response.json()
            for field in ("status", "service", "latestRunId", "bootstrapError"):
                assert body[field] == ready.json()[field]
            assert body["worker"]["healthy"] is True
            assert body["queue"] == ready.json()["queue"]
            assert body["backupFreshness"]["status"] == expected
            return body["backupFreshness"]

        status = json.loads(state_path.read_bytes())
        status["error"] = "synthetic path/\ud800"
        state_path.write_text(json.dumps(status))
        assert check_optional_problem("stale")["lastError"] == "synthetic path/?"

        last_backup_at = (now - timedelta(hours=1)).isoformat()
        state_path.write_text(
            json.dumps(
                {
                    "status": "deferred",
                    "reason": "time-budget",
                    "lastBackup": {"createdAt": last_backup_at},
                    "timeBudgetRuns": {
                        "count": 2,
                        "sinceBackupId": None,
                        "sinceCreatedAt": last_backup_at,
                        "lastEndedAt": now.isoformat(),
                    },
                    "lastError": "backup time budget exceeded\ud800",
                }
            )
        )
        stalled = check_optional_problem("stalled")
        assert stalled["lastError"] == "backup time budget exceeded?"
        assert stalled["ageSeconds"] is not None and stalled["ageSeconds"] < 7200

        for invalid in (b"{invalid", b" " * (1024 * 1024 + 1) + b"{}", b"[" * 10_000):
            state_path.write_bytes(invalid)
            check_optional_problem("unknown")

        original_open = os.open

        def unreadable(path, *args, **kwargs):
            if path == state_path:
                raise PermissionError("synthetic unreadable background status")
            return original_open(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", unreadable)
            check_optional_problem("unknown")
        state_path.unlink()
        if hasattr(os, "mkfifo"):
            os.mkfifo(state_path)
            check_optional_problem("unknown")


def test_api_recovers_after_worker_publishes_first_snapshot(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    data_root = tmp_path / "runtime"
    app = create_app(
        Settings(
            data_root=data_root,
            api_token="secret",
            embedded_worker=True,
        )
    )

    with TestClient(app) as client:
        before = client.get("/health").json()
        assert before["status"] == "degraded"
        assert before["bootstrapError"] == (
            "FileNotFoundError: no typed snapshot has been published"
        )

        typed_fixture(research_root, ArtifactStore(data_root))

        after = client.get("/health").json()
        assert after["status"] == "ok"
        assert after["bootstrapError"] is None
        assert client.get("/ready").json()["status"] == "ready"


def test_account_snapshot_dashboard_does_not_require_research_artifacts(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    data_root = tmp_path / "runtime"
    store = ArtifactStore(data_root)
    manifest = typed_fixture(research_root, store)
    excluded = {
        "research/technical.json",
        "research/valuation.json",
        "research/options.json",
    }
    seeded = store.immutable_snapshots.load(manifest.run_id)
    store.immutable_snapshots.publish(
        scope="accounts",
        source="accounts-only-fixture",
        artifacts=[ref for ref in seeded.manifest.artifacts if ref.key not in excluded],
    )

    app = create_app(
        Settings(
            data_root=data_root,
            api_token="secret",
            embedded_worker=True,
        )
    )
    with TestClient(app) as client:
        dashboard = client.get("/v1/dashboard")
        assert dashboard.status_code == 200
        assert dashboard.json()["technical"] == []
        assert dashboard.json()["valuations"] == []
        assert dashboard.json()["options"] == []
        assert dashboard.json()["researchAsOf"] == ""

        overview = client.get("/v1/dashboard/lens/overview")
        assert overview.status_code == 200
        assert overview.json()["accounts"]
        assert overview.json().get("technical", []) == []
        assert overview.json().get("valuations", []) == []


def test_dashboard_normalizes_legacy_cfd_account_type(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    analysis_path = report / "account_analysis_metrics.json"
    analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
    analysis["accounts"]["C"] = {
        "account": "C",
        "name": "Historical CFD (closed)",
        "accountType": "historical-cfd",
        "metricQuality": "realized_trade_proxy",
        "riskNote": "Legacy imported CFD snapshot.",
    }
    analysis_path.write_text(json.dumps(analysis), encoding="utf-8")
    synthetic_path = report / "yahoo_nav" / "synthetic_nav_metrics.json"
    synthetic = json.loads(synthetic_path.read_text(encoding="utf-8"))
    synthetic["C"] = {
        "ending_nav_gbp": 70.0,
        "net_external_flows_gbp": 100.0,
        "realized_profit_loss_gbp": -30.0,
        "reconciliation_gap_gbp": 0.0,
        "reconciliation_status": "ok",
        "closed_positions": 1,
        "overnight_charges_gbp": -5.0,
        "nav_quality": "realized_cash_equity_proxy",
        "true_nav_available": False,
    }
    synthetic_path.write_text(json.dumps(synthetic), encoding="utf-8")

    data_root = tmp_path / "runtime"
    store = ArtifactStore(data_root)
    typed_fixture(research_root, store)
    app = create_app(
        Settings(
            data_root=data_root,
            api_token="secret",
            embedded_worker=True,
        )
    )

    with TestClient(app) as client:
        dashboard = client.get("/v1/dashboard")

    assert dashboard.status_code == 200
    assert dashboard.json()["accountAnalysis"]["C"]["accountType"] == "cfd-imported"
    assert dashboard.json()["accountAnalysis"]["C"]["name"] == "CFD"


def test_dashboard_omits_legacy_cfd_analysis_without_active_import(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    report = research_root / "accounts" / "outputs" / "three-account-report"
    analysis_path = report / "account_analysis_metrics.json"
    analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
    analysis["accounts"]["C"] = {
        "account": "C",
        "name": "Historical CFD (closed)",
        "accountType": "historical-cfd",
        "metricQuality": "realized_trade_proxy",
        "riskNote": "Legacy imported CFD snapshot.",
    }
    analysis_path.write_text(json.dumps(analysis), encoding="utf-8")

    data_root = tmp_path / "runtime"
    store = ArtifactStore(data_root)
    typed_fixture(research_root, store)
    app = create_app(
        Settings(
            data_root=data_root,
            api_token="secret",
            embedded_worker=True,
        )
    )

    with TestClient(app) as client:
        dashboard = client.get("/v1/dashboard")

    assert dashboard.status_code == 200
    assert "C" not in dashboard.json()["accountAnalysis"]


def test_immutable_snapshot_views_are_cached_per_run(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    dashboard_calls = 0
    research_calls = 0
    real_dashboard = app_module.build_dashboard_data
    real_research = ResearchLedger.overview

    def counted_dashboard(*args, **kwargs):
        nonlocal dashboard_calls
        dashboard_calls += 1
        return real_dashboard(*args, **kwargs)

    def counted_research(self, *args, **kwargs):
        nonlocal research_calls
        research_calls += 1
        return real_research(self, *args, **kwargs)

    monkeypatch.setattr(app_module, "build_dashboard_data", counted_dashboard)
    monkeypatch.setattr(ResearchLedger, "overview", counted_research)
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
            dashboard_prewarm_seconds=0,
        )
    )

    with TestClient(app) as client:
        assert client.get("/v1/dashboard").status_code == 200
        assert client.get("/v1/dashboard").status_code == 200
        assert client.get("/v1/research?ticker=BE").status_code == 200
        assert client.get("/v1/research?ticker=BE").status_code == 200

    assert dashboard_calls == 1
    assert research_calls == 1


def test_dashboard_projections_share_a_run_without_evicting_each_other(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    builds: list[bool] = []
    real_dashboard = app_module.build_dashboard_data

    def counted_dashboard(*args, **kwargs):
        builds.append(kwargs["include_history"])
        return real_dashboard(*args, **kwargs)

    monkeypatch.setattr(app_module, "build_dashboard_data", counted_dashboard)
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
            dashboard_prewarm_seconds=0,
        )
    )

    with TestClient(app) as client:
        for path in (
            "/v1/dashboard/lens/overview?detail=summary",
            "/v1/dashboard/lens/holdings-positions",
            "/v1/dashboard/lens/analytics?detail=summary",
            "/v1/dashboard/lens/review",
        ):
            assert client.get(path).status_code == 200

    assert sorted(builds) == [False, True]


def test_new_runs_prewarm_both_dashboard_projections(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    warmed = threading.Event()
    builds: list[bool] = []
    history_reads: list[tuple[str, str]] = []
    real_dashboard = app_module.build_dashboard_data
    real_read = app_module.HistoryReader.read

    def counted_dashboard(*args, **kwargs):
        builds.append(kwargs["include_history"])
        return real_dashboard(*args, **kwargs)

    def counted_read(self, manifest, range_name, scope):
        result = real_read(self, manifest, range_name, scope)
        history_reads.append((range_name, scope))
        warmed.set()
        return result

    monkeypatch.setattr(app_module, "build_dashboard_data", counted_dashboard)
    monkeypatch.setattr(app_module.HistoryReader, "read", counted_read)
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
            dashboard_prewarm_seconds=0.05,
        )
    )

    with TestClient(app) as client:
        assert warmed.wait(10)
        assert client.get("/v1/dashboard/lens/review").status_code == 200
        assert client.get("/v1/dashboard/lens/overview?detail=summary").status_code == 200

    assert sorted(builds) == [False, True]
    # The new run's history index is built before anyone opens the overview.
    assert history_reads[0] == ("3M", "total")


def test_overview_lens_leaves_out_attributions_opened_on_another_trading_day(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)

    def entry(since: str, as_of: str) -> dict[str, object]:
        row = {"ticker": "BE", "name": "Bloom Energy", "contribution_gbp": "10.00"}
        return {"since": since, "as_of": as_of, "contributions": [row]}

    # Written before openings were kept per account: A's 1D opened at Friday's
    # observation and its 5D chain starts before the window.
    attributions = {
        "account/attribution/day.json": {
            "day": "2026-11-09",
            "accounts": {
                "A": entry("2026-11-06T16:00:00Z", "2026-11-09T08:10:00Z"),
                "B": entry("2026-11-09T08:00:00Z", "2026-11-09T08:10:00Z"),
            },
        },
        "account/attribution/window.json": {
            "start_day": "2026-11-03",
            "day": "2026-11-09",
            "accounts": {
                "A": entry("2026-11-02T16:00:00Z", "2026-11-09T08:10:00Z"),
                "B": entry("2026-11-03T08:00:00Z", "2026-11-09T08:10:00Z"),
            },
        },
    }
    previous = store.immutable_snapshots.latest()
    assert previous is not None
    store.immutable_snapshots.publish(
        scope="intraday",
        source="test",
        artifacts=[
            *previous.manifest.artifacts,
            *(
                store.immutable_artifacts.put_json(
                    key=key, payload=payload, kind="account_attribution", producer_version="test"
                )
                for key, payload in attributions.items()
            ),
        ],
    )
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=False,
            dashboard_prewarm_seconds=0,
        )
    )

    with TestClient(app) as client:
        lens = client.get("/v1/dashboard/lens/overview?detail=summary").json()

    assert set(lens["dayAttribution"]["accounts"]) == {"B"}
    assert set(lens["windowAttribution"]["accounts"]) == {"B"}


def test_watchlist_mutations_require_auth_and_preserve_pending_state(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    _fixture_watchlist(tmp_path / "runtime")
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=True,
        )
    )
    request = {
        "categoryId": "gics-45103020",
        "refresh": False,
        "security": {
            "ticker": "MSFT",
            "name": "Microsoft Corp",
            "exchange": "NASDAQ",
            "bloombergTicker": "MSFT US Equity",
            "figi": "BBG000BPH459",
            "securityType": "Common Stock",
            "alreadyWatched": False,
        },
    }
    with TestClient(app) as client:
        assert client.post("/v1/watchlist", json=request).status_code == 401
        response = client.post(
            "/v1/watchlist",
            json=request,
            headers={"Authorization": "Bearer secret"},
        )
        assert response.status_code == 202
        assert response.json()["item"]["ticker"] == "MSFT"
        assert response.json()["item"]["status"] == "pending"
        assert response.json()["item"]["categoryId"] == ""
        assert response.json()["item"]["researchThemeId"] is None
        assert response.json()["item"]["taxonomyStatus"] == "unclassified"
        assert response.json()["item"]["gics"] is None
        overview = client.get("/v1/research?ticker=MSFT").json()
        assert overview["selected"]["ticker"] == "MSFT"
        assert any(
            item["ticker"] == "MSFT"
            and item["status"] == "pending"
            and item["taxonomyStatus"] == "unclassified"
            for item in overview["instruments"]
        )
        removed = client.post(
            "/v1/watchlist/MSFT/remove",
            headers={"Authorization": "Bearer secret"},
        )
        assert removed.status_code == 200
        assert all(item["ticker"] != "MSFT" for item in client.get("/v1/watchlist").json()["items"])


def test_watchlist_refresh_is_scoped_to_the_selected_ticker(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    """A single-ticker research refresh must not recompute the whole watchlist."""

    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    _fixture_watchlist(tmp_path / "runtime")
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=False,
        )
    )
    with TestClient(app) as client:
        watched = client.get("/v1/watchlist").json()["items"]
        assert len(watched) > 1
        target = watched[0]["ticker"]

        response = client.post(
            f"/v1/watchlist/{target}/refresh",
            headers={"Authorization": "Bearer secret"},
        )
        assert response.status_code == 202
        job = response.json()["job"]
        assert job["scope"] == "research"
        assert job["tickers"] == [target]
        assert response.json()["item"]["status"] == "pending"
        refreshed = client.get("/v1/watchlist").json()["items"]
        assert next(item for item in refreshed if item["ticker"] == target)["status"] == "pending"

        # The sidebar pipeline card reports account freshness, so a research
        # job must never become the reported "latest full job".
        state = client.get("/v1/refresh-state").json()
        assert state["latestJob"]["jobId"] == job["jobId"]
        assert state["latestFullJob"] is None


def test_refresh_is_authenticated_and_publishes_new_snapshot(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=False,
        )
    )
    with TestClient(app) as client:
        assert client.post("/v1/jobs/refresh", json={}).status_code == 401
        response = client.post(
            "/v1/jobs/refresh",
            json={"scope": "research", "skipSync": True, "tickers": ["BE"]},
            headers={"Authorization": "Bearer secret"},
        )
        assert response.status_code == 202
        assert response.json()["trigger"] == "on_demand"
        job_id = response.json()["jobId"]

        payload = client.get(f"/v1/jobs/{job_id}").json()
        assert payload["status"] == "queued"
        assert payload["jobId"] == job_id
        assert payload["stages"][0]["name"] == "market.snapshot"


def test_valuation_assumptions_api_requires_auth_and_upserts(
    tmp_path: Path,
) -> None:
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="secret",
            embedded_worker=False,
        )
    )
    with TestClient(app) as client:
        overview = client.get("/v1/valuation/assumptions")
        assert overview.status_code == 200
        assert len(overview.json()["companies"]) >= 50

        unauthorized = client.put(
            "/v1/valuation/assumptions/BE",
            json={
                "scenarios": {
                    "base": {"revenueCagr": 0.21},
                },
                "source": "manual",
            },
        )
        assert unauthorized.status_code == 401

        response = client.put(
            "/v1/valuation/assumptions/BE",
            headers={"Authorization": "Bearer secret"},
            json={
                "scenarios": {
                    "base": {"revenueCagr": 0.21},
                },
                "source": "manual",
            },
        )
        assert response.status_code == 200
        company = next(item for item in response.json()["companies"] if item["ticker"] == "BE")
        assert company["scenarios"]["base"]["revenueCagr"] == 0.21

        history = client.get("/v1/valuation/assumptions/history?limit=20")
        assert history.status_code == 200
        entries = history.json()
        assert entries
        assert entries[0]["ticker"] == "BE"
        assert "base.revenueCagr" in entries[0]["changes"]


def test_review_evidence_is_typed_scoped_and_tied_to_snapshot(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    from trading_max.analytics.review_evidence import ReviewRules
    from trading_max.application.decision_stages import REVIEW_EVIDENCE_KEY

    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    old = store.immutable_snapshots.latest()
    assert old is not None
    evidence = store.immutable_artifacts.put_json(
        key=REVIEW_EVIDENCE_KEY,
        payload={
            "rules": ReviewRules.current().model_dump(),
            "accounts": {
                "A": {
                    "coverage": "complete",
                    "asOf": "2026-11-09T10:01:00Z",
                    "holdingMoves": [
                        {
                            "date": "2026-11-06",
                            "ticker": "SYN",
                            "quoteCurrency": "GBP",
                            "change": 0.056,
                            "basis": "short_history",
                            "priorReturns": 12,
                            "threshold": 0.05,
                        }
                    ],
                },
                "B": {"coverage": "partial"},
            },
        },
        kind="account_review_evidence",
        producer_version="test",
    )
    settings = Settings(data_root=tmp_path / "runtime", embedded_worker=False)
    with TestClient(create_app(settings)) as client:
        path = "/v1/dashboard/lens/"
        before = client.get(path + "review?detail=summary").json()
        assert before["reviewEvidence"]["accounts"]["A"] == {"coverage": "partial"}
        published = store.immutable_snapshots.publish(
            scope="accounts", source="test", artifacts=[*old.manifest.artifacts, evidence]
        )
        review = client.get(path + "review?detail=summary").json()
        assert review["runId"] == published.manifest.run_id
        assert review["reviewAsOf"] == "2026-11-09T10:01:00+00:00"
        assert review["reviewEvidence"]["rules"]["sessionMoveShare"] == 0.05
        assert review["reviewEvidence"]["rules"]["sessionMoveVolatility"] == {
            "multiple": 2.5,
            "lookbackSessions": 60,
            "minReturns": 20,
            "maxRowsPerHolding": 3,
        }
        [move] = review["reviewEvidence"]["accounts"]["A"]["holdingMoves"]
        assert move["ticker"] == "SYN"
        assert move["basis"] == "short_history"
        assert move["priorReturns"] == 12
        assert move["threshold"] == 0.05
        assert review["reviewEvidence"]["accounts"]["B"] == {"coverage": "partial"}
        for code in ("A", "B"):
            account = client.get(path + f"account-analysis?account={code}&detail=summary").json()
            assert set(account["reviewEvidence"]["accounts"]) == {code}
        cfd = client.get(path + "account-analysis?account=C&detail=summary").json()
        assert "reviewEvidence" not in cfd
        overview = client.get(path + "overview?detail=summary").json()
        assert "reviewEvidence" not in overview


def test_review_hides_old_fixed_threshold_moves_but_preserves_other_evidence(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
) -> None:
    from trading_max.analytics.review_evidence import ReviewRules
    from trading_max.application.decision_stages import REVIEW_EVIDENCE_KEY

    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    old = store.immutable_snapshots.latest()
    assert old is not None
    evidence = store.immutable_artifacts.put_json(
        key=REVIEW_EVIDENCE_KEY,
        payload={
            "rules": ReviewRules.current().model_dump(exclude={"session_move_volatility"}),
            "accounts": {
                "A": {
                    "coverage": "complete",
                    "holdingMoves": [
                        {
                            "date": "2026-11-06",
                            "ticker": "SYN",
                            "quoteCurrency": "GBP",
                            "change": 0.056,
                        }
                    ],
                    "cashSpans": [
                        {
                            "start": "2026-10-01",
                            "end": "2026-10-23",
                            "sessions": 17,
                            "peakShare": 0.16,
                            "averageShare": 0.13,
                        }
                    ],
                }
            },
        },
        kind="account_review_evidence",
        producer_version="test",
    )
    store.immutable_snapshots.publish(
        scope="accounts", source="test", artifacts=[*old.manifest.artifacts, evidence]
    )
    with TestClient(
        create_app(Settings(data_root=tmp_path / "runtime", embedded_worker=False))
    ) as client:
        result = client.get("/v1/dashboard/lens/review?detail=summary").json()["reviewEvidence"]
    assert result["rules"]["sessionMoveVolatility"]["multiple"] == 2.5
    assert result["accounts"]["A"]["coverage"] == "partial"
    assert "holdingMoves" not in result["accounts"]["A"]
    assert result["accounts"]["A"]["cashSpans"][0]["sessions"] == 17
