import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from trading_max.analytics.accounts import latest_snapshot_path, metrics_from_snapshot_file
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.broker_sync import BrokerSyncRequest, Trading212BrokerSync
from trading_max.application.errors import StageExecutionError, WorkerShutdown
from trading_max.application.stages import StageContext
from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore
from trading_max.ingestion.brokers import trading212 as broker

from hub.backend.tests.unit.test_trading212_adapter import (
    FakeClock,
    _credentials,
    _FakeClient,
    _live_cash_service,
    _SequenceSnapshotClient,
    _snapshot_payload,
)

DAY = date(2026, 8, 7)
NOW = datetime(2026, 8, 7, 12, tzinfo=UTC)
CASH = "Action,Time (UTC),ID,Total,Currency (Total)\nDeposit,2026-08-01 12:00:00,dep,10.01,GBP\n"


@pytest.mark.parametrize(
    ("ticker", "currency", "impact"), [("abcl_EQ", "GBX", "0.00"), ("AAA_US_EQ", "USD", "-2.36")]
)
def test_saved_snapshot_recovers_missing_fx_impact(tmp_path, ticker, currency, impact):
    with pytest.raises(FileNotFoundError, match="no Trading 212 snapshot"):
        latest_snapshot_path("invest", data_root=tmp_path)
    store = broker.ManagedAccountStore("invest", data_root=tmp_path)
    payload = _snapshot_payload()
    position = payload["positions"][0]
    position["instrument"].update(currency=currency, ticker=ticker)
    if currency == "USD":
        position["averagePricePaid"] = "43.82"
    del position["walletImpact"]["fxImpact"]
    path = store.write_snapshot(payload)
    assert latest_snapshot_path("invest", data_root=tmp_path) == path
    metrics = metrics_from_snapshot_file("invest", path)
    assert metrics.total_value_gbp == Decimal("110.00")
    assert metrics.positions[0].ticker == ("ABC" if currency == "GBX" else "AAA")
    assert metrics.positions[0].fx_impact_gbp == Decimal(impact)
    path.write_text("[]")
    with pytest.raises(ValueError, match="not an object"):
        metrics_from_snapshot_file("invest", path)


@pytest.mark.parametrize("wallet", [True, False])
def test_foreign_wallet_or_summary_cannot_be_used_as_pounds(wallet):
    payload = _snapshot_payload()
    target = payload["positions"][0]["walletImpact"] if wallet else payload["account_summary"]
    target["currency"] = "USD"
    with pytest.raises(broker.Trading212Error, match="GBP"):
        broker.snapshot_from_payload("invest", "live", payload)


def test_export_poll_ignores_unrelated_reports_and_waits_for_its_own():
    clock = FakeClock()
    finished = {"reportId": 7, "status": "Finished", "downloadLink": "https://fixture.invalid/7"}
    reports = iter(
        [[{**finished, "reportId": 8}], [{"reportId": 7, "status": "Processing"}], [finished]]
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=next(reports)))
    ) as http:
        assert clock.client(http).wait_for_export(7) == finished
    assert clock.delays == [65, 65]


@pytest.mark.parametrize(
    ("report", "reason"),
    [
        ({"status": "Failed"}, "ended with status Failed"),
        ({"status": "Finished"}, "without a downloadLink"),
        ({"status": "Processing"}, "did not finish"),
    ],
)
def test_unfinished_exports_never_produce_a_download(report, reason):
    response = [{"reportId": 7, **report}]
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=response))
    ) as http:
        error = TimeoutError if report["status"] == "Processing" else broker.Trading212ExportError
        with pytest.raises(error, match=reason):
            FakeClock().client(http).wait_for_export(7, timeout_seconds=0)


@pytest.mark.parametrize(
    ("method", "reply", "reason"),
    [
        ("account_summary", [], "account summary"),
        ("positions", {}, "positions"),
        ("pending_orders", {}, "pending orders"),
        ("cash_transactions", {}, "paginated"),
        ("recent_cash_transactions", {"items": {}}, "paginated"),
        ("list_exports", {}, "exports response"),
        ("request_export", {"reportId": "7"}, "integer reportId"),
    ],
)
def test_invalid_broker_response_is_not_an_empty_account(method, reply, reason):
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=reply))
    ) as http:
        client = FakeClock().client(http)
        with pytest.raises(broker.Trading212Error, match=reason):
            if method == "recent_cash_transactions":
                client.recent_cash_transactions(stop_references=frozenset())
            elif method == "request_export":
                client.request_export(NOW - timedelta(days=1), NOW)
            else:
                getattr(client, method)()


def test_lost_response_retries_summary_but_never_resubmits_export():
    attempts = []

    def handle(request):
        attempts.append(request.method)
        if len(attempts) == 2:
            return httpx.Response(200, json={"totalValue": "10.01"})
        raise httpx.ReadTimeout("synthetic")

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = FakeClock().client(http)
        assert client.account_summary() == {"totalValue": "10.01"}
        with pytest.raises(broker.Trading212Error, match="ReadTimeout"):
            client.request_export(NOW - timedelta(days=1), NOW)
    assert attempts == ["GET", "GET", "POST"]


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ("Action,Action\n", "duplicate"),
        ("Action,Time (UTC)\n", "missing required"),
        (CASH + "Deposit,2026-08-01 12:00:00,dep2,3.45\n", "does not match"),
    ],
)
def test_failed_export_merge_keeps_last_good_cash_ledger(tmp_path, bad, reason):
    destination = tmp_path / "verified.csv"
    destination.write_text(CASH)
    incoming = tmp_path / "new.csv"
    incoming.write_text(bad)
    with pytest.raises(broker.Trading212ExportSchemaError, match=reason):
        broker.merge_export_csv_files([destination, incoming], destination)
    assert destination.read_text() == CASH


@pytest.mark.parametrize(
    ("link", "reason"),
    [("http://fixture.invalid/7", "HTTPS URL"), ("https://fixture.invalid/7", "403")],
)
def test_rejected_download_keeps_verified_file(tmp_path, link, reason):
    destination = tmp_path / "verified.csv"
    destination.write_text(CASH)
    with (
        httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(403))) as http,
        pytest.raises(broker.Trading212ExportError, match=reason),
    ):
        FakeClock().client(http).download_export(link, destination)
    assert destination.read_text() == CASH
    assert not destination.with_suffix(".csv.part").exists()


def test_missing_cash_reference_cannot_replace_cached_movements(tmp_path):
    store = broker.ManagedAccountStore("invest", data_root=tmp_path)
    item = {"amount": "10.01", "currency": "GBP", "reference": "dep"}
    path = store.write_cash_transactions([item])
    with pytest.raises(broker.Trading212ExportError, match="missing its reference"):
        store.write_cash_transactions([{"amount": "10.02", "currency": "GBP"}])
    assert store.read_cash_transactions() == [item]
    path.write_text('{"items":[null]}')
    with pytest.raises(broker.Trading212ExportError, match="invalid items"):
        store.read_cash_transactions()


@pytest.mark.parametrize(
    ("profile", "reason"), [("isa", "profile mismatch"), ("invest", "no CSV path")]
)
def test_unattributed_export_is_not_a_reconciliation_source(tmp_path, profile, reason):
    store = broker.ManagedAccountStore("invest", data_root=tmp_path)
    store.root.mkdir(parents=True, exist_ok=True)
    store.manifest_path.write_text(json.dumps({"profile": profile}))
    with pytest.raises(broker.Trading212ExportError, match=reason):
        broker.latest_export_path("invest", data_root=tmp_path)


@pytest.mark.parametrize("stop", [True, False])
def test_snapshot_retry_is_interruptible_before_publication(tmp_path, stop):
    client = _SequenceSnapshotClient([_snapshot_payload("99.00"), _snapshot_payload()])
    service = _live_cash_service(tmp_path, client)
    service.stop_event = Event()
    if stop:
        service.stop_event.set()
        with pytest.raises(WorkerShutdown):
            service.snapshot_only(
                "invest", reconciliation_attempts=2, reconciliation_retry_seconds=0
            )
        assert client.snapshot_calls == 1
        assert not list(tmp_path.rglob("snapshot_*.json"))
    else:
        result = service.snapshot_only(
            "invest", reconciliation_attempts=2, reconciliation_retry_seconds=0
        )
        assert client.snapshot_calls == 2
        assert result["positions"][0]["walletImpact"]["currentValue"] == "100.00"


def test_invalid_sync_configuration_is_rejected_before_any_snapshot(tmp_path):
    client = _SequenceSnapshotClient([_snapshot_payload()])
    service = _live_cash_service(tmp_path, client)
    with pytest.raises(ValueError, match="attempts"):
        service.snapshot_only("invest", reconciliation_attempts=0)
    with pytest.raises(ValueError, match="retry_seconds"):
        service.snapshot_only("invest", reconciliation_retry_seconds=-1)
    with pytest.raises(ValueError, match="history floor"):
        service.sync(
            BrokerSyncRequest(
                profile="invest",
                export_start=DAY,
                export_end=DAY,
                history_floor=DAY + timedelta(days=1),
            )
        )
    assert client.snapshot_calls == 0


@pytest.mark.parametrize("previous", [False, True])
def test_partial_sync_retains_only_previously_verified_failed_account(
    tmp_path, monkeypatch, previous
):
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_START", DAY.isoformat())
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_FLOOR", DAY.isoformat())
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    isa = _snapshot_payload()
    isa["account_summary"]["id"] = 124
    service = Trading212BrokerSync(
        credentials_factory=lambda profile: _credentials().model_copy(update={"profile": profile}),
        client_factory=lambda creds, env: _FakeClient(
            isa if creds.profile == "isa" else _snapshot_payload()
        ),
        store_factory=lambda profile: broker.ManagedAccountStore(profile, data_root=tmp_path),
    )
    context = StageContext(job_id="synthetic", scope="accounts")

    def sync(request):
        if request.profile == "isa":
            raise TimeoutError("synthetic")
        return service.sync(request)

    stage = BrokerSyncStage(
        tmp_path, store, sync=service, account_fingerprints_loader=lambda: {"invest": "local:1:old"}
    )
    if previous:
        initial = stage.run(context)
        selection = store.get_json(initial.artifacts[-1].artifact_id).payload
        assert selection["account_fingerprints"]["isa"].startswith("legacy:0:")
        SnapshotStore(tmp_path, artifacts=store).publish(
            scope="accounts", source="synthetic", artifacts=initial.artifacts
        )
    stage.sync = SimpleNamespace(sync=sync)
    result = stage.run(context)
    assert result.artifacts[0].key == "raw/trading212/invest.json"
    selection = store.get_json(result.artifacts[-1].artifact_id).payload
    assert selection["sync_errors"] == {"isa": "broker.sync_failed"}
    if previous:
        assert selection["profiles"] == ["invest", "isa"]
        assert "account_fingerprints" not in selection
        assert result.artifacts[1] == initial.artifacts[1]
    else:
        assert selection["profiles"] == ["invest"]
        assert selection["account_fingerprints"]["invest"].startswith("local:1:")
    totals = [
        Decimal(store.get_json(ref.artifact_id).payload["account"]["total_value"])
        for ref in result.artifacts[:-1]
    ]
    assert totals == [Decimal("110.00")] * (2 if previous else 1)


def test_intraday_summary_preserved_without_unverified_position_analysis(tmp_path):
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    service = _live_cash_service(tmp_path, _FakeClient(_snapshot_payload("98.73")))
    service.sleep = lambda seconds: None
    stage = BrokerSyncStage(tmp_path, store, sync=service, profiles=("invest",))
    result = stage.run(StageContext(job_id="live", scope="intraday", trigger="intraday"))
    ref = result.artifacts[0]
    assert ref.key == "raw/trading212/live/invest.json"
    assert ref.quality.coverage == "live_snapshot_only; positions_unreconciled"
    assert "GBP -1.27" in result.warnings[-1]
    assert store.get_json(ref.artifact_id).payload["account_summary"]["totalValue"] == "110.00"


def test_sync_rejects_invalid_profiles_and_window(tmp_path, monkeypatch):
    stage = BrokerSyncStage(
        tmp_path, ContentAddressedArtifactStore(tmp_path / "artifacts"), profiles=("isa", "isa")
    )
    with pytest.raises(StageExecutionError) as caught:
        stage.run(StageContext(job_id="sync", scope="accounts"))
    assert caught.value.code == "broker.no_accounts"
    monkeypatch.delenv("TRADING_MAX_BROKER_EXPORT_START", raising=False)
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_LOOKBACK_DAYS", "366")
    with pytest.raises(ValueError, match="between 1 and 365"):
        stage._window(now=NOW)


def test_export_window_rejects_nonpositive_or_future_intervals():
    tomorrow = DAY + timedelta(days=1)
    with pytest.raises(ValueError, match="before start"):
        broker.export_window(tomorrow, DAY, now=NOW)
    with pytest.raises(ValueError, match="future"):
        broker.export_window(DAY, tomorrow, now=NOW)
    with pytest.raises(ValueError, match="one second"):
        broker.export_window(DAY, DAY, now=NOW.replace(hour=0))
    with pytest.raises(ValueError, match="timezone-aware"):
        broker.utc_iso(NOW.replace(tzinfo=None))


def test_pending_order_does_not_add_to_portfolio_value():
    source = _snapshot_payload()
    source["account_summary"]["cash"].update(availableToTrade="8.67", reservedForOrders="1.33")
    replies = iter([source["account_summary"], source["positions"], [{"value": "1.33"}]])
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=next(replies)))
    ) as http:
        raw = FakeClock().client(http).snapshot(include_pending_orders=True)
    assert raw["pending_orders"] == [{"value": "1.33"}]
    raw["fetched_at_utc"] = NOW
    summary = broker.snapshot_from_payload("invest", "live", raw).account
    assert (summary.cash_total, summary.total_value) == (Decimal("10.00"), Decimal("110.00"))


def test_cash_pages_with_versioned_cursor_keep_every_movement():
    first = {"amount": "10.01", "currency": "GBP", "reference": "dep"}
    second = {"amount": "-0.02", "currency": "GBP"}
    pages = iter(
        [
            {"items": [first], "nextPagePath": "/api/v0/equity/history/transactions?cursor=2"},
            {"items": [second]},
        ]
    )

    def handle(req):
        assert req.url.path == "/api/v0/equity/history/transactions"
        return httpx.Response(200, json=next(pages))

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = FakeClock().client(http)
        assert client.cash_transactions() == [first, second]
        assert client.last_cash_transaction_currencies == {"dep": ["GBP"]}


def test_incomplete_ledger_cannot_be_merged_or_verified(tmp_path):
    path = tmp_path / "absent.csv"
    with pytest.raises(broker.Trading212Error, match="at least one"):
        broker.reconcile_csv_files([], [])
    with pytest.raises(broker.Trading212ExportError, match="at least one"):
        broker.merge_export_csv_files([], path)
    with pytest.raises(FileNotFoundError, match="missing Trading 212"):
        broker.merge_export_csv_files([path], path)
    assert not path.exists()


@pytest.mark.parametrize(("held", "conflict"), [(True, True), (False, True), (False, False)])
def test_invalid_trade_export_never_publishes_a_reconciliation(tmp_path, held, conflict):
    class BrokenExport(_FakeClient):
        def download_export(self, download_link, destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(
                CASH + "Deposit,2026-08-01 12:00:00,dep,10.02,GBP\n"
                if conflict
                else CASH.replace("Deposit", "Market buy")
            )
            return destination

    payload = _snapshot_payload()
    if not held:
        payload["positions"] = []
        payload["account_summary"]["investments"].update(
            currentValue="0", totalCost="0", unrealizedProfitLoss="0"
        )
        payload["account_summary"]["totalValue"] = "10.00"
    service = _live_cash_service(tmp_path, BrokenExport(payload))
    request = BrokerSyncRequest(
        profile="invest", export_start=DAY, export_end=DAY, history_floor=DAY
    )
    with pytest.raises(
        broker.Trading212ExportSchemaError, match="conflicting" if conflict else "securities"
    ):
        service.sync(request)
    assert broker.latest_export_path("invest", data_root=tmp_path) is None
