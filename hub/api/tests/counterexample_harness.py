"""Shared offline runtime harness and fixtures for money counterexample tests."""

from __future__ import annotations

import csv
import io
import socket
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from starlette.testclient import TestClient
from trading_max.analytics.fx import HistoricalFxResolver
from trading_max.application.account_review_stages import AccountReviewStage
from trading_max.application.account_stages import (
    AccountCapitalRecoveryStage,
    AccountDilutedCostStage,
    AccountPolicyStage,
)
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.broker_sync import Trading212BrokerSync
from trading_max.application.cfd_stages import CfdAccountStage
from trading_max.application.decision_stages import AccountDecisionStage
from trading_max.application.nav_stages import AccountNavStage
from trading_max.infrastructure import SqliteJobQueue
from trading_max.ingestion.brokers.trading212 import ManagedAccountStore, Trading212Credentials
from trading_max.reference import (
    SecurityEntityRecord,
    SecurityMasterCatalog,
    classification_for_code,
)
from trading_max.worker import runner as worker_runner
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.typed_jobs import TypedJobManager
from trading_max_api.watchlist import WatchlistStore

FULL_INVEST_COLUMNS = (
    "Action",
    "Time (UTC)",
    "ISIN",
    "Ticker",
    "Name",
    "No. of shares",
    "Price / share",
    "Currency (Price / share)",
    "Exchange rate",
    "Total",
    "Currency (Total)",
    "Currency conversion fee",
    "Result",
    "ID",
)
CASH_ONLY_COLUMNS = ("Action", "Time (UTC)", "Total", "Currency (Total)", "ID")
CFD_COLUMNS = (
    "Record Type",
    "Date (UTC)",
    "Account currency",
    "Instrument",
    "Symbol",
    "Instrument currency",
    "Direction",
    "Units",
    "Position ID",
    "Order ID",
    "Date opened (UTC)",
    "Date closed (UTC)",
    "Average price (instrument currency)",
    "Exchange rate",
    "Result (account currency)",
    "FX fee (account currency)",
    "Result after FX fee (account currency)",
    "Overnight interest (account currency)",
    "Dividend adjustment (account currency)",
    "Total result (account currency)",
    "Transaction ID",
    "Transaction type",
    "Amount (account currency)",
    "Info",
)


class KnownDefectFailure(AssertionError):
    """Raised only when an expected counterexample fails due to its tracked defect."""


@contextmanager
def expect_defect(defect_id: str) -> Iterator[None]:
    """Tag AssertionErrors from the defect assertion block as KnownDefectFailure.

    Precondition, setup, and non-defect errors (KeyError, HTTP 500, offline
    socket violations, unexpected stage crashes) escape unaltered so pytest
    reports them as real failures rather than swallowing them as xfail.
    """
    try:
        yield
    except KnownDefectFailure:
        raise
    except AssertionError as exc:
        raise KnownDefectFailure(f"{defect_id}: {exc}") from exc


def assert_job_succeeded_or_known_defect(
    job: Any,
    *,
    defect_id: str,
    expected_stage_errors: Mapping[str, Sequence[str]],
) -> None:
    """Allow expected stage failures matching exact per-stage tokens; fail others loudly."""
    if job.status.value == "succeeded":
        return
    failed = [s for s in job.stages if s.status == "failed"]
    failed_names = {s.name for s in failed}
    assert failed and failed_names <= set(expected_stage_errors), (
        f"unexpected job failure stages {sorted(failed_names)} (expected subset of "
        f"{sorted(expected_stage_errors)}): {job.error}"
    )
    for stage in failed:
        err_low = (stage.error or "").lower()
        required = expected_stage_errors[stage.name]
        assert required and all(tok.lower() in err_low for tok in required), (
            f"stage {stage.name} error {stage.error!r} did not match tracked defect "
            f"{defect_id} requirements {required!r}"
        )
    raise KnownDefectFailure(f"{defect_id}: stage(s) {sorted(failed_names)} failed: {job.error}")


def assert_isolation_published_or_known_defect(
    job: Any,
    store: ArtifactStore,
    *,
    defect_id: str,
    previous_run_id: str | None,
    expected_stage_errors: Mapping[str, Sequence[str]],
) -> Any:
    """Verify healthy-account publication succeeded, or fail only on the exact tracked defect.

    Allows an isolated job to record a per-account stage failure/status for the broken
    account as long as ``snapshot.publish`` succeeded and updated the published manifest;
    if publication did not happen, only the exact tracked stage error converts to
    ``KnownDefectFailure`` so unrelated stage/I/O failures remain ordinary failures.
    """
    failed = [s for s in job.stages if s.status == "failed"]
    allowed_failed = set(expected_stage_errors)
    unexpected = [s for s in failed if s.name not in allowed_failed]
    assert not unexpected, f"unexpected failed stages {[s.name for s in unexpected]}: {job.error}"

    pub_stage = next((s for s in job.stages if s.name == "snapshot.publish"), None)
    manifest = store.latest_manifest()
    published_fresh = (
        pub_stage is not None
        and pub_stage.status == "succeeded"
        and manifest is not None
        and manifest.run_id != previous_run_id
    )
    if published_fresh:
        return manifest

    assert failed, (
        f"snapshot.publish did not publish a fresh manifest without a tracked stage "
        f"failure (status={job.status.value}, pub={pub_stage}): {job.error}"
    )
    for stage in failed:
        err_low = (stage.error or "").lower()
        required = expected_stage_errors[stage.name]
        assert required and all(tok.lower() in err_low for tok in required), (
            f"stage {stage.name} error {stage.error!r} did not match tracked defect "
            f"{defect_id} requirements {required!r}"
        )
    raise KnownDefectFailure(
        f"{defect_id}: stage(s) {sorted(s.name for s in failed)} aborted "
        f"snapshot.publish: {job.error}"
    )


def format_csv(columns: Sequence[str], rows: Sequence[Mapping[str, str]]) -> str:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(columns), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in columns})
    return stream.getvalue()


def invest_row(
    action: str,
    when: str,
    total: str,
    *,
    rid: str = "",
    isin: str = "",
    ticker: str = "",
    name: str = "",
    shares: str = "",
    price: str = "",
    price_currency: str = "",
    exchange_rate: str = "",
    total_currency: str = "GBP",
    conversion_fee: str = "0",
    result: str = "",
) -> dict[str, str]:
    return {
        "Action": action,
        "Time (UTC)": when,
        "ISIN": isin,
        "Ticker": ticker,
        "Name": name or ticker,
        "No. of shares": shares,
        "Price / share": price,
        "Currency (Price / share)": price_currency,
        "Exchange rate": exchange_rate,
        "Total": total,
        "Currency (Total)": total_currency,
        "Currency conversion fee": conversion_fee,
        "Result": result,
        "ID": rid,
    }


def cfd_tx_csv(rows: Sequence[tuple[str, str, str, str]]) -> str:
    stream = io.StringIO(newline="")
    cols = [
        "Record Type",
        "Date (UTC)",
        "Account currency",
        "Transaction ID",
        "Transaction type",
        "Amount (account currency)",
        "Info",
    ]
    writer = csv.DictWriter(stream, fieldnames=cols, lineterminator="\n")
    writer.writeheader()
    for tx_id, tx_type, amount, occurred_at in rows:
        writer.writerow(
            {
                "Record Type": "Transaction",
                "Date (UTC)": occurred_at,
                "Account currency": "GBP",
                "Transaction ID": tx_id,
                "Transaction type": tx_type,
                "Amount (account currency)": amount,
                "Info": "",
            }
        )
    return stream.getvalue()


def snapshot_payload(
    *,
    fetched_at_utc: str,
    cash_gbp: str,
    investments_gbp: str,
    positions: Sequence[Mapping[str, str]] = (),
    realized_pnl: str = "0.00",
    account_id: int = 101,
) -> dict[str, Any]:
    total_gbp = str(Decimal(cash_gbp) + Decimal(investments_gbp))
    total_cost = sum(
        (Decimal(p.get("total_cost_gbp", p["current_value_gbp"])) for p in positions), Decimal("0")
    )
    unrealized = Decimal(investments_gbp) - total_cost
    raw_positions = [
        {
            "instrument": {
                "ticker": pos["ticker"],
                "name": pos.get("name", pos["ticker"]),
                "isin": pos["isin"],
                "currency": pos.get("price_currency", "GBP"),
            },
            "quantity": pos["quantity"],
            "currentPrice": pos.get("current_price", "100.00"),
            "averagePricePaid": pos.get("average_price", pos.get("current_price", "100.00")),
            "walletImpact": {
                "currency": "GBP",
                "currentValue": pos["current_value_gbp"],
                "totalCost": pos.get("total_cost_gbp", pos["current_value_gbp"]),
                "unrealizedProfitLoss": str(
                    Decimal(pos["current_value_gbp"])
                    - Decimal(pos.get("total_cost_gbp", pos["current_value_gbp"]))
                ),
                "fxImpact": "0",
            },
        }
        for pos in positions
    ]
    return {
        "schema_version": 1,
        "fetched_at_utc": fetched_at_utc,
        "account_summary": {
            "id": account_id,
            "currency": "GBP",
            "totalValue": total_gbp,
            "cash": {
                "availableToTrade": cash_gbp,
                "reservedForOrders": "0.00",
                "inPies": "0.00",
            },
            "investments": {
                "currentValue": investments_gbp,
                "totalCost": str(total_cost),
                "realizedProfitLoss": realized_pnl,
                "unrealizedProfitLoss": str(unrealized),
            },
        },
        "positions": raw_positions,
    }


def seed_security_master(root: Path, *, as_of: str = "2026-11-05") -> None:
    specs = [
        ("US0000000001", "AAA", "Alpha Corp"),
        ("US0000000002", "BBB", "Beta Corp"),
        ("US0000000003", "CCC", "Gamma Corp"),
        ("US0000000099", "ZZZ", "Unpriced Corp"),
    ]
    records = [
        SecurityEntityRecord(
            entity_id=f"isin:{isin}",
            canonical_ticker=ticker,
            entity_name=name,
            security_type="EQUITY",
            provider_security_type="Common Stock",
            market_sector="Equity",
            gics_eligibility="eligible",
            ticker_aliases=[ticker, f"{ticker}_US_EQ"],
            name_aliases=[name],
            isins=[isin],
            profile_sector="Technology",
            profile_industry="Software",
            gics=classification_for_code("45103010", source="test-fixture", as_of=as_of),
            source="test-fixture",
            as_of=as_of,
        )
        for isin, ticker, name in specs
    ]
    path = root / "reference" / "security-master.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        SecurityMasterCatalog(as_of=as_of, records=records).model_dump_json(by_alias=True),
        encoding="utf-8",
    )


class FakeSyncClient:
    """In-memory synthetic Trading 212 broker client for full-pipeline tests."""

    def __init__(
        self,
        *,
        columns: Sequence[str],
        rows: Sequence[Mapping[str, str]],
        snapshot_payload: dict[str, Any],
    ) -> None:
        self._columns = tuple(columns)
        self._rows = [dict(r) for r in rows]
        self._snapshot = snapshot_payload
        self._windows: dict[int, tuple[datetime, datetime]] = {}
        self._next_id = 1

    def __enter__(self) -> FakeSyncClient:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def snapshot(self, *, include_pending_orders: bool = False) -> dict[str, Any]:
        del include_pending_orders
        return self._snapshot

    def cash_transactions(self, *, stop_references: frozenset[str] = frozenset()) -> list[dict]:
        del stop_references
        return []

    def request_export(self, time_from: datetime, time_to: datetime) -> int:
        rid = self._next_id
        self._next_id += 1
        self._windows[rid] = (time_from, time_to)
        return rid

    def wait_for_export(self, report_id: int) -> dict[str, Any]:
        tf, tt = self._windows[report_id]
        return {
            "reportId": report_id,
            "status": "Finished",
            "downloadLink": str(report_id),
            "timeFrom": tf.isoformat(),
            "timeTo": tt.isoformat(),
        }

    def download_export(self, download_link: str, destination: Path) -> Path:
        tf, tt = self._windows[int(download_link)]
        matched: list[dict[str, str]] = []
        for row in self._rows:
            raw_ts = row["Time (UTC)"].strip().replace(" ", "T")
            if raw_ts.endswith("Z"):
                raw_ts = raw_ts[:-1] + "+00:00"
            ts = datetime.fromisoformat(raw_ts)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if tf <= ts.astimezone(UTC) <= tt:
                matched.append(row)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(format_csv(self._columns, matched), encoding="utf-8")
        return destination


def history_loader_from_maps(
    series_map: Mapping[str, Mapping[date, Decimal]],
) -> Callable[[str, date, date], pd.DataFrame]:
    def loader(symbol: str, start: date, end: date) -> pd.DataFrame:
        series = series_map.get(symbol)
        if not series:
            return pd.DataFrame()
        rows = {
            pd.Timestamp(day): {"Close": float(val), "Stock Splits": 0.0}
            for day, val in sorted(series.items())
            if start <= day <= end
        }
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame.from_dict(rows, orient="index").sort_index()

    return loader


def bdate_series(start: str, end: str, value: str) -> dict[date, Decimal]:
    dec = Decimal(value)
    return {ts.date(): dec for ts in pd.bdate_range(start, end)}


def forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_provider(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("unexpected external network call during offline counterexample test")

    def fail_dns(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("unexpected DNS lookup during offline counterexample test")

    def fail_connect(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("unexpected network socket connection during offline test")

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def guarded_connect(sock: socket.socket, address: Any) -> Any:
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            raise AssertionError(f"unexpected IPv4/IPv6 connect to {address!r} in offline test")
        return orig_connect(sock, address)

    def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            raise AssertionError(f"unexpected IPv4/IPv6 connect_ex to {address!r} in offline test")
        return orig_connect_ex(sock, address)

    monkeypatch.setattr("yfinance.download", fail_provider)
    monkeypatch.setattr("yfinance.Ticker", fail_provider)
    monkeypatch.setattr("trading_max.analytics.market_history.daily_history", fail_provider)
    monkeypatch.setattr(socket, "getaddrinfo", fail_dns)
    monkeypatch.setattr(socket, "create_connection", fail_connect)
    monkeypatch.setattr(urllib.request, "urlopen", fail_provider)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)


def wire_offline_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    history_loader: Callable[[str, date, date], pd.DataFrame],
    clients: Mapping[str, FakeSyncClient],
    sync_window: tuple[date, date],
    history_floor: str,
    security_master_as_of: str | None = None,
) -> tuple[ArtifactStore, TypedJobManager]:
    forbid_network(monkeypatch)
    seed_security_master(tmp_path, as_of=security_master_as_of or sync_window[1].isoformat())
    monkeypatch.setenv("TRADING_MAX_ENV", "development")
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_FLOOR", history_floor)
    monkeypatch.setattr(BrokerSyncStage, "_window", staticmethod(lambda **_kw: sync_window))

    fx_resolver = HistoricalFxResolver(tmp_path / "raw" / "fx", history_loader=history_loader)
    broker_sync = Trading212BrokerSync(
        credentials_factory=lambda profile: Trading212Credentials(
            profile=profile,
            api_key=f"synthetic-key-{profile}",
            api_secret="synthetic-secret",
        ),
        client_factory=lambda creds, _env: clients[creds.profile],
        store_factory=lambda profile: ManagedAccountStore(
            profile, data_root=tmp_path / "trading212"
        ),
        sleep=lambda _seconds: None,
    )
    monkeypatch.setattr(
        "trading_max.application.runtime.AccountNavStage",
        partial(AccountNavStage, history_loader=history_loader),
    )
    monkeypatch.setattr(
        "trading_max.application.runtime.AccountDecisionStage",
        partial(AccountDecisionStage, history_loader=history_loader, events_loader=lambda _s: []),
    )
    monkeypatch.setattr(
        "trading_max.application.runtime.AccountPolicyStage",
        partial(AccountPolicyStage, fx_resolver=fx_resolver),
    )
    monkeypatch.setattr(
        "trading_max.application.runtime.AccountDilutedCostStage",
        partial(AccountDilutedCostStage, fx_resolver=fx_resolver),
    )
    monkeypatch.setattr(
        "trading_max.application.runtime.AccountCapitalRecoveryStage",
        partial(AccountCapitalRecoveryStage, fx_resolver=fx_resolver),
    )
    monkeypatch.setattr(
        "trading_max.application.runtime.AccountReviewStage",
        partial(AccountReviewStage, fx_resolver=fx_resolver),
    )
    monkeypatch.setattr(
        "trading_max.application.runtime.CfdAccountStage",
        partial(CfdAccountStage, fx_resolver=fx_resolver),
    )
    monkeypatch.setattr(
        "trading_max.application.runtime.BrokerSyncStage",
        lambda *args, **kwargs: BrokerSyncStage(*args, **{**kwargs, "sync": broker_sync}),
    )

    store = ArtifactStore(tmp_path)
    manager = TypedJobManager(
        store,
        WatchlistStore(tmp_path),
        broker_profiles_loader=lambda: tuple(clients),
        intraday_history_loader_factory=lambda: lambda *_args, **_kwargs: pd.DataFrame(),
    )
    return store, manager


def run_job_via_sqlite(
    manager: TypedJobManager,
    *,
    scope: str = "accounts",
    skip_sync: bool = False,
) -> Any:
    worker = manager._build_worker(worker_id="counterexample-worker", lease_seconds=60)
    try:
        with _capture_raw_job_errors() as raw_errors:
            queued = manager.submit(scope, skip_sync=skip_sync)  # type: ignore[arg-type]
            assert worker.run_once()
        return _with_raw_errors(manager.get(queued.job_id), raw_errors)
    finally:
        worker.close()


@contextmanager
def _capture_raw_job_errors() -> Iterator[dict[tuple[str, str | None], str]]:
    """Record each failure's raw text before the queue redacts it.

    The worker and the queue keep only redacted diagnostics (OBS-2).
    Counterexamples track each defect by the internal failure message, so the
    harness passes the raw text to the queue and keeps a copy. The queue still
    redacts what it stores.
    """
    captured: dict[tuple[str, str | None], str] = {}
    original_set_stage = SqliteJobQueue.set_stage
    original_fail = SqliteJobQueue.fail
    original_task_diagnostic = worker_runner.format_task_diagnostic
    original_exception_summary = worker_runner.format_exception_summary

    def raw_task_diagnostic(error_code: str | None, message: str | None = None, **_: Any) -> str:
        return message or error_code or "task_failed"

    def raw_exception_summary(exc: BaseException, **_: Any) -> str:
        return str(exc)

    def set_stage(
        self: SqliteJobQueue,
        job_id: str,
        worker_id: str,
        stage_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        if kwargs.get("error_message") is not None:
            captured[(job_id, stage_name)] = kwargs["error_message"]
        original_set_stage(self, job_id, worker_id, stage_name, *args, **kwargs)

    def fail(self: SqliteJobQueue, job_id: str, worker_id: str, **kwargs: Any) -> Any:
        captured[(job_id, None)] = kwargs["error_message"]
        return original_fail(self, job_id, worker_id, **kwargs)

    SqliteJobQueue.set_stage = set_stage  # type: ignore[method-assign]
    SqliteJobQueue.fail = fail  # type: ignore[method-assign]
    worker_runner.format_task_diagnostic = raw_task_diagnostic  # type: ignore[assignment]
    worker_runner.format_exception_summary = raw_exception_summary  # type: ignore[assignment]
    try:
        yield captured
    finally:
        SqliteJobQueue.set_stage = original_set_stage  # type: ignore[method-assign]
        SqliteJobQueue.fail = original_fail  # type: ignore[method-assign]
        worker_runner.format_task_diagnostic = original_task_diagnostic
        worker_runner.format_exception_summary = original_exception_summary


def _with_raw_errors(job: Any, raw_errors: Mapping[tuple[str, str | None], str]) -> Any:
    stages = [
        stage.model_copy(update={"error": raw_errors.get((job.job_id, stage.name), stage.error)})
        for stage in job.stages
    ]
    return job.model_copy(
        update={"stages": stages, "error": raw_errors.get((job.job_id, None), job.error)}
    )


def assert_stage_succeeded(job: Any, stage_name: str) -> None:
    stage = next(item for item in job.stages if item.name == stage_name)
    assert stage.status == "succeeded", f"{stage_name} failed: {stage.error}"


def api_client(tmp_path: Path) -> TestClient:
    return TestClient(
        create_app(
            Settings(
                data_root=tmp_path,
                api_token="synthetic-secret",
                embedded_worker=False,
                llm_provider="fake",
            )
        )
    )


def close_decimal(actual: object, expected: Decimal, tol: Decimal = Decimal("1e-6")) -> bool:
    if actual is None:
        return False
    return abs(Decimal(str(actual)) - expected) <= tol


def read_published_nav_rows(store: ArtifactStore, account_code: str = "A") -> list[dict[str, str]]:
    manifest = store.latest_manifest()
    assert manifest is not None, "no published snapshot manifest found"
    text = store.read_text(manifest.run_id, f"account/nav/daily_nav_{account_code.lower()}.csv")
    return list(csv.DictReader(io.StringIO(text)))


def seed_baseline_invest_and_isa_for_cfd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ArtifactStore, TypedJobManager]:
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "100.00", rid="D0"),
        invest_row(
            "Market buy",
            "2026-01-02 15:00:00",
            "100.00",
            rid="B0",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    snap = snapshot_payload(
        fetched_at_utc="2026-01-05T20:00:00Z",
        cash_gbp="0.00",
        investments_gbp="100.00",
        positions=[
            {
                "ticker": "AAA",
                "name": "Alpha Corp",
                "isin": "US0000000001",
                "quantity": "1",
                "current_price": "100.00",
                "average_price": "100.00",
                "current_value_gbp": "100.00",
                "total_cost_gbp": "100.00",
                "price_currency": "GBP",
            }
        ],
    )
    clients = {
        "invest": FakeSyncClient(columns=FULL_INVEST_COLUMNS, rows=rows, snapshot_payload=snap),
        "isa": FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=rows,
            snapshot_payload={**snap, "account_summary": {**snap["account_summary"], "id": 102}},
        ),
    }
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-06", "1.25"),
            "AAA.L": bdate_series("2025-12-15", "2026-01-06", "100.00"),
            "AAA": bdate_series("2025-12-15", "2026-01-06", "100.00"),
        }
    )
    store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients=clients,
        sync_window=(date(2026, 1, 1), date(2026, 1, 5)),
        history_floor="2026-01-01",
        security_master_as_of="2026-01-05",
    )
    completed = run_job_via_sqlite(manager, scope="accounts", skip_sync=False)
    assert completed.status.value == "succeeded", completed.error
    return store, manager
