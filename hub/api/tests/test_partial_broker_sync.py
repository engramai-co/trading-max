from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from trading_max.application import AccountSnapshotStage, BrokerSyncStage, StageRegistry
from trading_max.application.account_selection import SELECTION_KEY
from trading_max.application.broker_stages import broker_snapshot_key
from trading_max.application.nav_stages import (
    AccountDayAttributionStage,
    AccountIntradayNavStage,
    AccountNavStage,
)
from trading_max.application.research_stages import TypedPublishSnapshotStage
from trading_max.infrastructure import job_queue
from trading_max.ingestion.brokers import trading212
from trading_max.worker import LIVE_LANE_TRIGGERS, DurableWorker
from trading_max_api.agent.deps import ALL_ACCOUNT_SCOPES, AssistantDeps
from trading_max_api.agent.tools import Scoped, read_portfolio_overview
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.dashboard import build_dashboard_data, published_broker
from trading_max_api.routes.system import _retained_holdings
from trading_max_api.typed_jobs import _verified_account_evidence

from hub.backend.tests.integration.test_sqlite_queue import make_queue
from hub.backend.tests.unit.test_trading212_adapter import FakeClock, _snapshot_payload


class InterruptedDownload(httpx.SyncByteStream):
    def __iter__(self):
        yield b"Action,Time (UTC)"
        raise httpx.ReadTimeout("synthetic signed URL")


class Broker:
    failed = ()
    minute = 0

    def __init__(self, tmp_path):
        self.destination = tmp_path / "export.csv"

    def snapshot_only(self, profile, *, live=True, **kwargs):
        if profile in self.failed:
            raise trading212.Trading212HTTPError(401, "unauthorized")
        payload = _snapshot_payload()
        payload["environment"] = "live" if profile == "invest" else "demo"
        payload["account_summary"]["id"] = 101 if profile == "invest" else 102
        minute = self.minute[profile] if isinstance(self.minute, dict) else self.minute
        payload["fetched_at_utc"] = f"2026-08-07T12:{minute:02}:00Z"
        cash = 11 if live and minute == 0 else 10 + minute
        payload["account_summary"]["cash"]["availableToTrade"] = str(cash)
        payload["account_summary"]["totalValue"] = str(100 + cash)
        for values in (
            payload["account_summary"]["investments"],
            payload["positions"][0]["walletImpact"],
        ):
            values["unrealizedProfitLoss"] = str(10 + minute)
            values["totalCost"] = str(90 - minute)
        return payload

    def sync(self, request):
        profile = request.profile
        if profile in self.failed:
            transport = httpx.MockTransport(
                lambda _: httpx.Response(200, stream=InterruptedDownload())
            )
            with httpx.Client(transport=transport) as http:
                FakeClock().client(http).download_export(
                    "https://fixture.invalid/7", self.destination
                )
        payload = self.snapshot_only(profile, live=False)
        return SimpleNamespace(
            snapshot=trading212.snapshot_from_payload(profile, payload["environment"], payload),
            reconciliation=SimpleNamespace(status="verified"),
        )


@pytest.fixture
def portfolio(tmp_path):
    store = ArtifactStore(tmp_path)
    artifacts = store.immutable_artifacts
    snapshots = store.immutable_snapshots
    snapshots.publish(
        scope="accounts",
        source="seed",
        artifacts=[
            artifacts.put_json(
                key="account/synthetic_nav_metrics.json", payload={"A": {}, "B": {}}
            ).ref,
            artifacts.put_json(key="account/policy_metrics.json", payload={}).ref,
        ],
    )
    broker = Broker(tmp_path)
    registry = StageRegistry(
        [
            BrokerSyncStage(tmp_path, artifacts, sync=broker),
            AccountSnapshotStage(tmp_path, artifacts),
            AccountNavStage(artifacts, snapshots),
            AccountIntradayNavStage(artifacts, snapshots),
            AccountDayAttributionStage(artifacts, snapshots),
            TypedPublishSnapshotStage(artifacts, snapshots),
        ]
    )
    queue = make_queue(tmp_path)
    worker = DurableWorker(
        queue, registry, account_evidence=partial(_verified_account_evidence, store)
    )

    def refresh(minute, *failed, live=False, checks=None):
        broker.minute, broker.failed = minute, failed
        nav = ("accounts.intraday_nav", "accounts.day_attribution") if live else ("accounts.nav",)
        stages = ("broker.sync", "accounts.snapshot", *nav, "snapshot.publish")
        job = queue.enqueue(
            "live" if live else "accounts",
            trigger="live" if live else "performance" if checks else "on_demand",
            stages=[(name, registry.get(name).version) for name in stages],
            account_checks=checks,
        )
        assert worker.run_once()
        return queue.get(job.job_id)

    try:
        yield store, queue, refresh
    finally:
        worker.close()
        queue.database.close()


@pytest.mark.parametrize(("profile", "code"), [("invest", "A"), ("isa", "B")])
@pytest.mark.parametrize("prior", [False, True])
def test_stream_timeout_isolated_at_download(portfolio, tmp_path, profile, code, prior):
    store, _, refresh = portfolio
    if prior:
        assert refresh(0).status == "succeeded"
    job = refresh(10, profile)
    assert job.status == "succeeded", job.error_message
    assert not (tmp_path / "export.csv.part").exists()
    run = job.snapshot_run_id
    statuses = store.read_json(run, "account/nav/status.json")
    accounts = published_broker(store, run)["accounts"]
    healthy = "B" if code == "A" else "A"
    assert float(accounts[healthy]["total_value_gbp"]) == 120
    assert statuses[healthy]["status"] == "current"
    if prior:
        assert statuses[code]["status"] == "retained"
        assert float(accounts[code]["total_value_gbp"]) == 110
        assert statuses[code]["asOf"] == "2026-08-07T12:00:00Z"
    else:
        assert statuses[code]["status"] == "unavailable"
        assert code not in accounts
        assert [row["code"] for row in build_dashboard_data(store)["accounts"]] == [healthy]
    assert refresh(20).status == "succeeded"
    assert all(
        row["status"] == "current"
        for row in store.read_json(
            store.latest_manifest().run_id, "account/nav/status.json"
        ).values()
    )


@pytest.mark.parametrize(("profile", "code"), [("invest", "A"), ("isa", "B")])
def test_live_auth_failure_preserves_verified_times_and_aligned_balance(portfolio, profile, code):
    store, queue, refresh = portfolio
    assert refresh(0).status == "succeeded"
    assert refresh(10, live=True).status == "succeeded"
    prior = queue.pending_account_checks()[code]
    history = "account/nav/valuation_history.json"
    previous = store.read_json(store.latest_manifest().run_id, history)
    healthy = "B" if code == "A" else "A"
    for minute in (20, 30):
        job = refresh(minute, profile, live=True)
        assert job.status == "succeeded", job.error_message
        run = job.snapshot_run_id
        assert store.read_json(run, "account/selection.json")["sync_errors"] == {
            profile: "broker.intraday_snapshot_failed"
        }
        assert store.read_json(run, history) == previous
        assert queue.pending_account_checks()[code] == prior
        dashboard = build_dashboard_data(store)
        accounts = {row["code"]: row for row in dashboard["accounts"]}
        assert accounts[healthy]["totalValueGbp"] == 110 + minute
        assert accounts[healthy]["asOf"] == f"2026-08-07T12:{minute}:00Z"
        assert accounts[code]["totalValueGbp"] == 120
        assert accounts[code]["asOf"] == "2026-08-07T12:10:00Z"
        assert dashboard["totalValueGbp"] == 240
        assert dashboard["totalUnrealizedPnlGbp"] == 40
        assert dashboard["latestModelDayReturn"] is None
        deps = AssistantDeps(store.latest_manifest(), ALL_ACCOUNT_SCOPES, store)
        overview = read_portfolio_overview(deps, Scoped(scope="broker_total"))
        assert overview["data"]["total_value_gbp"] == dashboard["totalValueGbp"]
        assert overview["data"]["cash_gbp"] == dashboard["totalCashGbp"]
        assert overview["data"]["unrealized_pnl_gbp"] == 40
        cited = _retained_holdings(store, store.latest_manifest(), "holdings-positions", None)
        assert cited.position_as_of == dashboard["positionAsOf"]
        assert cited.total_invested_gbp == dashboard["totalInvestedGbp"]
        assert all(row.allocation_pct is None for row in cited.holdings)
    assert refresh(40, "invest", "isa", live=True).status == "failed"
    assert store.latest_manifest().run_id == run
    assert refresh(50, live=True).status == "succeeded"
    assert build_dashboard_data(store)["totalValueGbp"] == 320


def test_partial_live_update_uses_more_recent_reconciled_balance(portfolio):
    store, _, refresh = portfolio
    assert refresh(0).status == "succeeded"
    assert refresh(10, live=True).status == "succeeded"
    assert refresh(20).status == "succeeded"
    assert refresh(30, "isa", live=True).status == "succeeded"
    dashboard = build_dashboard_data(store)
    assert [row["totalValueGbp"] for row in dashboard["accounts"]] == [140, 130]
    assert dashboard["totalValueGbp"] == 260
    assert dashboard["totalUnrealizedPnlGbp"] == 60
    assert dashboard["latestModelDayReturn"] is None


@pytest.mark.parametrize("live_finishes_last", [False, True])
def test_interleaved_reads_keep_profit_with_the_latest_complete_balance(
    portfolio, live_finishes_last
):
    store, _, refresh = portfolio
    assert refresh(0).status == "succeeded"
    assert refresh(10, live=not live_finishes_last).status == "succeeded"
    assert refresh({"invest": 5, "isa": 11}, live=live_finishes_last).status == "succeeded"
    dashboard = build_dashboard_data(store)
    assert dashboard["totalValueGbp"] == 236
    assert dashboard["totalUnrealizedPnlGbp"] == 36
    assert [row["unrealizedPnlGbp"] for row in dashboard["accounts"]] == [20, 21]
    cited = _retained_holdings(store, store.latest_manifest(), "holdings-positions", None)
    assert cited.total_unrealized_pnl_gbp == 36
    deps = AssistantDeps(store.latest_manifest(), ALL_ACCOUNT_SCOPES, store)
    overview = read_portfolio_overview(deps, Scoped(scope="broker_total"))
    assert overview["data"]["total_value_gbp"] == 236
    assert overview["data"]["unrealized_pnl_gbp"] == 36


@pytest.mark.parametrize(("missing", "visible"), [("isa", "A"), ("invest", "B")])
def test_live_totals_follow_only_accounts_with_a_verified_baseline(portfolio, missing, visible):
    store, _, refresh = portfolio
    assert refresh(0, missing).status == "succeeded"
    healthy = "invest" if visible == "A" else "isa"
    for minute, failed, value in ((10, (), 120), (20, (missing,), 130), (30, (healthy,), 130)):
        assert refresh(minute, *failed, live=True).status == "succeeded"
        dashboard = build_dashboard_data(store)
        assert [row["code"] for row in dashboard["accounts"]] == [visible]
        assert dashboard["accounts"][0]["totalValueGbp"] == value
        assert dashboard["totalValueGbp"] == value
        assert dashboard["totalUnrealizedPnlGbp"] == value - 100
        assert dashboard["latestModelDayReturn"] is None
        assert all(row.get("allocationPct") is None for row in dashboard["holdings"])
        deps = AssistantDeps(store.latest_manifest(), ALL_ACCOUNT_SCOPES, store)
        overview = read_portfolio_overview(deps, Scoped(scope="broker_total"))
        assert overview["data"]["total_value_gbp"] == value
    assert refresh(40).status == "succeeded"
    assert build_dashboard_data(store)["totalValueGbp"] == 300


@pytest.mark.parametrize(
    ("first", "second", "recover_live"), [("isa", "invest", True), ("invest", "isa", False)]
)
def test_alternating_first_failures_wait_for_a_paired_balance(
    portfolio, first, second, recover_live
):
    store, _, refresh = portfolio
    assert refresh(0, first).status == "succeeded"
    app = create_app(Settings(data_root=store.data_root, embedded_worker=False))
    overview = "/v2/dashboard/lens/overview"
    holdings = "/v2/dashboard/lens/holdings-positions"
    with TestClient(app) as client:
        for minute, failed, live in ((10, second, False), (20, first, False), (30, second, True)):
            job = refresh(minute, failed, live=live)
            assert job.status == "succeeded"
            pin = {"run_id": job.snapshot_run_id, "detail": "summary"}
            data = client.get(overview).json()
            assert {row["code"] for row in data["accounts"]} == {"A", "B"}
            assert "householdTotalValueGbp" not in data
            for result in (
                data,
                client.get(holdings).json(),
                client.get(holdings, params=pin).json(),
            ):
                assert len(result["holdings"]) == 2
                assert "totalValueGbp" not in result and "totalCashGbp" not in result
                assert "totalInvestedGbp" not in result and "totalUnrealizedPnlGbp" not in result
            assert client.get(overview, params=pin).status_code == 404
            deps = AssistantDeps(store.latest_manifest(), ALL_ACCOUNT_SCOPES, store)
            assert (
                read_portfolio_overview(deps, Scoped(scope="broker_total"))["status"]
                == "unavailable"
            )
            for row in data["accounts"]:
                selected = client.get(overview, params={**pin, "scope": row["profile"]}).json()
                assert selected["citedAccount"]["totalValueGbp"] == row["totalValueGbp"]

        assert refresh(40, live=recover_live).status == "succeeded"
        assert client.get(overview).json()["totalValueGbp"] == 300
        assert client.get(overview, params=pin).status_code == 404


def test_partial_reconciliation_keeps_more_recent_complete_live_balance(portfolio):
    store, _, refresh = portfolio
    assert refresh(0).status == "succeeded"
    assert refresh(10, live=True).status == "succeeded"
    assert refresh(20, "isa").status == "succeeded"
    dashboard = build_dashboard_data(store)
    assert dashboard["totalValueGbp"] == 240
    assert dashboard["totalUnrealizedPnlGbp"] == 40
    assert [row["totalValueGbp"] for row in dashboard["accounts"]] == [130, 120]


def test_late_reconciliation_supersedes_only_older_aligned_live_totals(portfolio):
    store, _, refresh = portfolio
    assert refresh(0).status == "succeeded"
    assert refresh(10, live=True).status == "succeeded"
    assert refresh(30, "isa", live=True).status == "succeeded"

    def assert_balances(invest):
        dashboard = build_dashboard_data(store)
        assert dashboard["totalValueGbp"] == 260
        assert dashboard["totalUnrealizedPnlGbp"] == 60
        assert dashboard["totalCashGbp"] == 60
        assert [row["totalValueGbp"] for row in dashboard["accounts"]] == [invest, 130]
        cited = _retained_holdings(store, store.latest_manifest(), "holdings-positions", None)
        assert cited.total_unrealized_pnl_gbp == 60
        deps = AssistantDeps(store.latest_manifest(), ALL_ACCOUNT_SCOPES, store)
        overview = read_portfolio_overview(deps, Scoped(scope="broker_total"))
        assert overview["data"]["total_value_gbp"] == 260
        assert overview["data"]["unrealized_pnl_gbp"] == 60

    assert refresh(20).status == "succeeded"
    assert_balances(140)
    assert refresh(40, "isa", live=True).status == "succeeded"
    assert_balances(150)


def test_live_success_is_independent_of_previous_nav_failure(portfolio):
    store, _, refresh = portfolio
    assert refresh(0).status == "succeeded"
    assert refresh(10, "isa").status == "succeeded"
    job = refresh(20, "invest", live=True)
    assert job.status == "succeeded"
    dashboard = build_dashboard_data(store)
    assert [row["totalValueGbp"] for row in dashboard["accounts"]] == [120, 130]
    assert dashboard["totalValueGbp"] == 220
    assert store.read_json(job.snapshot_run_id, "account/selection.json")["sync_errors"] == {
        "invest": "broker.intraday_snapshot_failed"
    }
    assert (
        store.read_json(job.snapshot_run_id, "account/nav/status.json")["B"]["status"] == "retained"
    )
    assert refresh(30, live=True).status == "succeeded"
    assert build_dashboard_data(store)["totalValueGbp"] == 280


@pytest.mark.parametrize("covered", [True, False])
def test_retained_raw_snapshot_cannot_confirm_a_same_second_live_check(
    portfolio, monkeypatch, covered
):
    _, queue, refresh = portfolio
    now = datetime(2026, 8, 7, 12, 1, tzinfo=UTC)
    monkeypatch.setattr(job_queue, "_now", lambda: now)
    assert refresh(0).status == "succeeded"
    assert refresh(0, live=True).status == "succeeded"
    checks = queue.pending_account_checks()
    assert refresh(10, "invest", checks=checks).status == "succeeded"
    assert not queue.pending_account_checks()
    if covered:
        assert refresh(20).status == "succeeded"
    now += timedelta(seconds=30)
    assert queue.pending_account_checks() == ({} if covered else {"A": checks["A"]})


@pytest.mark.parametrize("same_instant", [True, False])
def test_partial_reconciliation_retries_only_uncovered_evidence(
    tmp_path, monkeypatch, same_instant
):
    now = datetime(2026, 8, 7, 12, tzinfo=UTC)
    monkeypatch.setattr(job_queue, "_now", lambda: now)
    queue = make_queue(tmp_path)
    checks = {code: job_queue.AccountEvidence(now, code) for code in "AB"}

    def live(evidence):
        job = queue.enqueue("live", trigger="live")
        queue.claim("live", allowed_triggers=LIVE_LANE_TRIGGERS)
        queue.complete(job.job_id, "live", snapshot_run_id="live", account_evidence=evidence)

    live(checks)
    now += timedelta(seconds=1)
    job = queue.enqueue("accounts", trigger="performance", account_checks=checks)
    queue.claim("main")
    stale = job_queue.AccountEvidence(now - timedelta(minutes=1), "old")
    queue.complete(
        job.job_id,
        "main",
        snapshot_run_id="partial",
        account_evidence={"A": stale, "B": checks["B"]},
    )
    queue.database.close()
    queue = make_queue(tmp_path)
    try:
        now += timedelta(seconds=29)
        live({"A": checks["A"]})
        assert queue.pending_account_checks() == {}
        now += timedelta(seconds=1)
        retry = queue.pending_account_checks()
        assert retry == {"A": checks["A"]}
        job = queue.enqueue("accounts", trigger="performance", account_checks=retry)
        assert queue.pending_account_checks() == {}
        queue.claim("main")
        now += timedelta(seconds=1)
        observed_at = checks["A"].observed_at if same_instant else now
        newer = {"A": job_queue.AccountEvidence(observed_at, "new")}
        live(newer)
        queue.complete(
            job.job_id, "main", snapshot_run_id="partial-again", account_evidence={"A": stale}
        )
        assert queue.pending_account_checks() == newer
        with pytest.raises(job_queue.QueueConflict):
            queue.enqueue("accounts", trigger="performance", account_checks=retry)
        now += timedelta(seconds=1)
        job = queue.enqueue("accounts", trigger="performance", account_checks=newer)
        queue.claim("main")
        queue.complete(job.job_id, "main", snapshot_run_id="covered", account_evidence=newer)
        now += timedelta(hours=1)
        assert queue.pending_account_checks() == {}
    finally:
        queue.database.close()


@pytest.mark.parametrize(
    ("profile", "environment", "account_id", "live", "compatible"),
    [
        ("invest", "demo", 100, False, False),
        ("invest", "demo", 101, False, False),
        ("isa", "demo", 103, False, False),
        ("invest", "demo", 100, True, False),
        ("invest", "live", 101, True, True),
        ("isa", "demo", 102, False, True),
    ],
)
def test_legacy_replay_checks_each_broker_identity(
    portfolio, monkeypatch, profile, environment, account_id, live, compatible
):
    store, _, refresh = portfolio
    original = Broker.snapshot_only

    def changed(self, requested, **kwargs):
        payload = original(self, requested, **kwargs)
        if requested == profile:
            payload["environment"] = environment
            payload["account_summary"]["id"] = account_id
        return payload

    if live:
        prior = refresh(0)
    else:
        with monkeypatch.context() as old:
            old.setattr(Broker, "snapshot_only", changed)
            prior = refresh(0)
    assert prior.status == "succeeded"
    if live and compatible:
        prior = refresh(10, live=True)
    if live:
        monkeypatch.setattr(Broker, "snapshot_only", changed)
    current = refresh(20, "isa" if profile == "invest" else "invest", live=live)
    assert current.status == "succeeded"
    with TestClient(
        create_app(Settings(data_root=store.data_root, embedded_worker=False))
    ) as client:
        for suffix in (
            "",
            "/lens/overview",
            "/lens/holdings-positions",
            "/lens/holdings-lookthrough",
        ):
            result = client.get("/v1/dashboard" + suffix)
            assert result.status_code == (200 if compatible else 503)
            if compatible:
                if suffix:
                    assert result.json()["runId"] == prior.snapshot_run_id
                if suffix == "/lens/holdings-lookthrough":
                    continue
                assert result.json()["totalValueGbp"] == (240 if live else 220)
                assert all(row["allocationPct"] is not None for row in result.json()["holdings"])
        latest = client.get("/v2/dashboard/lens/holdings-positions").json()
        assert latest["runId"] == current.snapshot_run_id
        assert all("allocationPct" not in row for row in latest["holdings"])


@pytest.mark.parametrize("missing_raw", [True, False])
def test_legacy_replay_requires_the_published_scope_and_source(portfolio, missing_raw):
    store, _, refresh = portfolio
    assert refresh(0).status == "succeeded"
    assert refresh(10, "isa").status == "succeeded"
    snapshots = store.immutable_snapshots
    refs = {ref.key: ref for ref in snapshots.latest().manifest.artifacts}
    if missing_raw:
        del refs[broker_snapshot_key("isa", intraday=False)]
    else:
        refs[SELECTION_KEY] = store.immutable_artifacts.put_json(
            key=SELECTION_KEY, payload={"profiles": ["invest"]}
        ).ref
    current = snapshots.publish(scope="accounts", source="test", artifacts=list(refs.values()))
    with TestClient(
        create_app(Settings(data_root=store.data_root, embedded_worker=False))
    ) as client:
        assert client.get("/v1/dashboard/lens/holdings-positions").status_code == 503
        latest = client.get("/v2/dashboard/lens/overview").json()
        assert latest["runId"] == current.manifest.run_id
