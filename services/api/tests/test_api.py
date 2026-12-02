from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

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


def test_backup_freshness_age_and_running_boundaries(tmp_path):
    now = datetime(2026, 12, 2, 15, tzinfo=UTC)
    path = tmp_path / "background-status.json"
    assert backup_freshness(tmp_path, now).status == "unknown"
    for age, state, started, expected in [
        (timedelta(hours=24), "succeeded", timedelta(minutes=1), "fresh"),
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
        assert result.age_seconds == age.total_seconds()
        assert result.last_error == "synthetic backup error"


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
