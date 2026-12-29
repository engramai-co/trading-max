"""Application use case for a strict, read-only Trading 212 sync.

The use case owns orchestration; the broker adapter owns HTTP and CSV details.
Keeping this boundary here means the durable worker can call one typed
operation without importing a command-line compatibility layer or parsing
stdout.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

from trading_max.analytics.historical_nav import validate_cash_only_csv_currencies
from trading_max.domain import DomainModel
from trading_max.infrastructure.redaction import format_exception_summary
from trading_max.ingestion.brokers.trading212 import (
    BrokerPosition,
    BrokerSnapshot,
    ManagedAccountStore,
    ReconciliationResult,
    Trading212Client,
    Trading212Credentials,
    Trading212Error,
    Trading212ExportSchemaError,
    Trading212ExportTerminated,
    Trading212IdentityError,
    Trading212RateLimiter,
    Trading212RateLimitError,
    Trading212ReconciliationError,
    account_identity,
    broker_snapshot_reconciliation,
    export_window,
    inspect_export_csv,
    latest_export_metadata,
    latest_export_path,
    merge_export_csv_files,
    reconcile_csv_files,
    snapshot_from_payload,
    utc_iso,
    validate_broker_snapshot,
)

from .errors import WorkerShutdown

LOGGER = logging.getLogger(__name__)


class BrokerEnvironmentChanged(Trading212Error):
    code = "broker.account_changed"
    retryable = False


class BrokerSyncRequest(DomainModel):
    """Inputs for one deterministic account sync."""

    profile: str
    environment: str | None = None
    export_start: date
    export_end: date
    include_pending_orders: bool = False
    strict_reconcile: bool = True
    coverage: Literal[
        "complete",
        "incomplete",
        "unsupported_corporate_action",
    ] = "complete"
    coverage_note: str = ""
    history_floor: date = date(2016, 1, 1)
    complete_history: bool = True
    include_credential_fingerprint: bool = False
    selected_profiles: tuple[str, ...] = ()


class BrokerSyncResult(DomainModel):
    """Durable outputs from a successful broker sync."""

    profile: str
    environment: str
    snapshot_path: str
    export_path: str
    snapshot: BrokerSnapshot
    reconciliation: ReconciliationResult
    credential_fingerprint: str | None = None


class _Client(Protocol):
    def __enter__(self) -> _Client: ...

    def __exit__(self, *_: object) -> None: ...

    def snapshot(self, *, include_pending_orders: bool = False) -> dict: ...

    def request_export(self, time_from, time_to) -> int: ...

    def wait_for_export(self, report_id: int) -> dict: ...

    def download_export(self, download_link: str, destination: Path) -> Path: ...

    def cash_transactions(
        self,
        *,
        stop_references: frozenset[str] = frozenset(),
    ) -> list[dict]: ...


type _Read = tuple[Trading212Credentials, str, ManagedAccountStore, _Client, dict]


class Trading212BrokerSync:
    """Sync one account and fail before registration on reconciliation errors."""

    def __init__(
        self,
        *,
        credentials_factory: Callable[
            [str], Trading212Credentials
        ] = Trading212Credentials.from_sources,
        client_factory: Callable[[Trading212Credentials, str], _Client] | None = None,
        store_factory: Callable[[str], ManagedAccountStore] = ManagedAccountStore,
        sleep: Callable[[float], None] = time.sleep,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.credentials_factory = credentials_factory
        self.client_factory = client_factory or self._new_client
        self.store_factory = store_factory
        self.sleep = sleep
        self.stop_event = stop_event
        self._rate_limits_lock = threading.Lock()
        self._rate_limits: dict[tuple[str, str], Trading212RateLimiter] = {}

    def rate_limiter(self, profile: str, environment: str = "live") -> Trading212RateLimiter:
        """Return the shared in-process rate limiter for one broker account."""
        key = (environment, profile)
        with self._rate_limits_lock:
            limiter = self._rate_limits.get(key)
            if limiter is None:
                limiter = Trading212RateLimiter()
                self._rate_limits[key] = limiter
            return limiter

    def _wait(self, seconds: float) -> None:
        if self.stop_event is None:
            self.sleep(seconds)
        elif self.stop_event.wait(seconds):
            raise WorkerShutdown("worker stopped during Trading 212 wait")

    def _new_client(self, credentials: Trading212Credentials, environment: str) -> Trading212Client:
        limiter = self.rate_limiter(credentials.profile, environment)
        return Trading212Client(
            credentials, environment=environment, sleep=self._wait, rate_limiter=limiter
        )

    def _connection(
        self, profile: str, environment: str | None
    ) -> tuple[Trading212Credentials, str, ManagedAccountStore]:
        credentials = self.credentials_factory(profile)
        if credentials.environment is not None:
            environment = credentials.environment
        elif environment is None:
            environment = os.environ.get("T212_ENVIRONMENT", "live")
        store = self.store_factory(profile)
        previous = latest_export_metadata(profile, data_root=store.data_root)
        if previous is not None and previous.get("environment") != environment:
            raise BrokerEnvironmentChanged("Trading 212 environment differs from retained history")
        return credentials, environment, store

    @contextmanager
    def _read(self, profile, environment, include_pending_orders, prepared=None):
        if isinstance(prepared, Exception):
            raise prepared
        if prepared is not None:
            yield prepared
            return
        credentials, environment, store = self._connection(profile, environment)
        with self.client_factory(credentials, environment) as client:
            raw = client.snapshot(include_pending_orders=include_pending_orders)
            yield credentials, environment, store, client, raw

    def first_reads(
        self, profiles: tuple[str, ...], stack: ExitStack
    ) -> dict[str, _Read | Exception]:
        if len(profiles) < 2 or any(self.store_factory(p).has_account_history() for p in profiles):
            return {}
        identities = set()
        reads = {}
        for profile in profiles:
            try:
                read = stack.enter_context(self._read(profile, None, False))
            except (Trading212Error, TimeoutError, ConnectionError, ValueError) as exc:
                reads[profile] = exc
                continue
            _, environment, _, _, raw = read
            identity = account_identity(environment, raw["account_summary"].get("id"))
            if identity in identities:
                raise Trading212IdentityError("broker.duplicate_account")
            identities.add(identity)
            reads[profile] = read
        return reads

    @staticmethod
    def _reconcile_exports(
        export_paths: Sequence[Path],
        positions: Sequence[BrokerPosition],
        *,
        coverage: Literal[
            "complete",
            "incomplete",
            "unsupported_corporate_action",
        ],
        coverage_note: str,
    ) -> ReconciliationResult:
        try:
            return reconcile_csv_files(
                export_paths,
                positions,
                coverage=coverage,
                coverage_note=coverage_note,
            )
        except Trading212ExportSchemaError:
            if not positions:
                validate_cash_only_csv_currencies(export_paths)
            raise

    @staticmethod
    def _existing_export(
        store: ManagedAccountStore,
        request: BrokerSyncRequest,
    ) -> tuple[Path | None, date | None, date | None, list[int]]:
        metadata = latest_export_metadata(request.profile, data_root=store.data_root)
        if metadata is None or metadata.get("environment") != request.environment:
            return None, None, None, []
        reconciliation = metadata.get("reconciliation") or {}
        if reconciliation.get("status") != "verified":
            return None, None, None, []
        path = latest_export_path(request.profile, data_root=store.data_root)
        report = metadata.get("report") or {}
        time_from = str(report.get("time_from") or "")
        try:
            start = date.fromisoformat(time_from[:10])
        except ValueError:
            start = None
        try:
            through = datetime.fromisoformat(str(report.get("time_to") or ""))
            if through.tzinfo is None:
                raise ValueError
            end = (through.astimezone(UTC) + timedelta(seconds=1)).date() - timedelta(days=1)
        except ValueError:
            end = None
        report_ids = [
            value
            for value in (report.get("component_report_ids") or [report.get("report_id")])
            if isinstance(value, int)
        ]
        return path, start, end, report_ids

    @staticmethod
    def _download_window(
        *,
        client: _Client,
        store: ManagedAccountStore,
        environment: str,
        start_date: date,
        end_date: date,
        historical: bool = False,
    ) -> tuple[Path, dict, int]:
        time_from, time_to = export_window(start_date, end_date)
        mutable_window = end_date >= datetime.now(UTC).date()
        pending_end = end_date if historical else None
        cached = (
            []
            if mutable_window
            else sorted(
                path
                for path in store.exports_dir.glob(
                    f"from_{start_date.isoformat()}_to_{end_date.isoformat()}_t212_"
                    f"{store.profile}_*.csv"
                )
                if not path.stem.endswith("_consolidated")
            )
        )
        for candidate in reversed(cached):
            try:
                if datetime.fromtimestamp(candidate.stat().st_mtime, UTC).date() <= end_date:
                    continue
                inspect_export_csv(candidate)
                cached_report_id = int(candidate.stem.rsplit("_", 1)[-1])
            except (Trading212Error, ValueError):
                continue
            return (
                candidate,
                {
                    "reportId": cached_report_id,
                    "status": "Finished",
                    "timeFrom": utc_iso(time_from),
                    "timeTo": utc_iso(time_to),
                    "dataIncluded": "cached_official_export",
                },
                cached_report_id,
            )
        report_id = store.matching_pending(
            environment=environment,
            time_from=time_from,
            time_to=time_to,
            window_end=pending_end,
        )
        if report_id is not None and mutable_window:
            downloaded = store.export_destination(
                report_id=report_id,
                start=start_date,
                end=end_date,
            )
            if downloaded.is_file():
                store.clear_pending(window_end=pending_end)
                report_id = None
        if report_id is None:
            report_id = client.request_export(time_from, time_to)
            store.save_pending(
                report_id=report_id,
                environment=environment,
                time_from=time_from,
                time_to=time_to,
                window_end=pending_end,
            )
        try:
            report = client.wait_for_export(report_id)
        except Trading212ExportTerminated:
            store.clear_pending(window_end=pending_end)
            raise
        destination = store.export_destination(
            report_id=report_id,
            start=start_date,
            end=end_date,
        )
        client.download_export(report["downloadLink"], destination)
        report = {**report, "timeTo": report.get("timeTo") or utc_iso(time_to)}
        store.clear_pending(window_end=pending_end)
        return destination, report, report_id

    def sync(
        self, request: BrokerSyncRequest, *, prepared: _Read | Exception | None = None
    ) -> BrokerSyncResult:
        export_window(request.export_start, request.export_end)
        if request.history_floor > request.export_start:
            raise ValueError("history floor cannot be after export start")
        with self._read(
            request.profile, request.environment, request.include_pending_orders, prepared
        ) as read:
            credentials, environment, store, client, raw_snapshot = read
            request = request.model_copy(update={"environment": environment})
            snapshot = snapshot_from_payload(
                request.profile,
                request.environment,
                raw_snapshot,
            )

            store.bind_account(
                request.environment,
                raw_snapshot["account_summary"].get("id"),
                request.selected_profiles,
            )
            cash_reader = getattr(client, "cash_transactions", None)
            cash_transactions: list[dict] | None = None
            observed_cash_currencies: dict[str, list[str]] = {}
            if callable(cash_reader):
                cached_cash_transactions, observed_cash_currencies = store.read_cash_history()
                recheck_conflicts = (
                    not snapshot.positions
                    and request.complete_history
                    and bool(observed_cash_currencies)
                )
                known_references = frozenset(
                    str(item.get("reference") or "")
                    for item in cached_cash_transactions
                    if item.get("reference")
                )
                new_cash_transactions = cash_reader(
                    stop_references=frozenset() if recheck_conflicts else known_references,
                )
                if recheck_conflicts:
                    refreshed = {
                        str(item.get("reference") or "").strip() for item in new_cash_transactions
                    }
                    cached_cash_transactions = [
                        item
                        for item in cached_cash_transactions
                        if str(item.get("reference") or "").strip() not in refreshed
                    ]
                    for reference in refreshed:
                        observed_cash_currencies.pop(reference, None)
                raw_observed = getattr(client, "last_cash_transaction_currencies", None)
                if not snapshot.positions and isinstance(raw_observed, Mapping):
                    for reference, values in raw_observed.items():
                        observed_cash_currencies.setdefault(reference, []).extend(values)
                cash_transactions = [*new_cash_transactions, *cached_cash_transactions]

            existing_path, existing_start, existing_end, component_report_ids = (
                self._existing_export(
                    store,
                    request,
                )
            )
            current_path, report, report_id = self._download_window(
                client=client,
                store=store,
                environment=request.environment,
                start_date=request.export_start,
                end_date=request.export_end,
            )
            component_report_ids.append(report_id)
            export_paths = [path for path in (existing_path, current_path) if path is not None]
            oldest_start = request.export_start
            if existing_start and existing_end and existing_end >= oldest_start - timedelta(days=1):
                oldest_start = min(oldest_start, existing_start)
            reconciliation = self._reconcile_exports(
                export_paths,
                snapshot.positions,
                coverage=request.coverage,
                coverage_note=request.coverage_note,
            )

            anchor = store.history_anchor(request.environment, oldest_start)
            while (
                request.coverage == "complete"
                and (reconciliation.status == "mismatch" or request.complete_history)
                and oldest_start > request.history_floor
            ):
                older_end = oldest_start - timedelta(days=1)
                older_start = max(
                    request.history_floor,
                    older_end - timedelta(days=364),
                )
                if existing_start and existing_end and existing_start <= existing_end < older_end:
                    older_start = max(older_start, existing_end + timedelta(days=1))
                if older_start < anchor < oldest_start:
                    older_start = anchor
                try:
                    older_path, _older_report, older_report_id = self._download_window(
                        client=client,
                        store=store,
                        environment=request.environment,
                        start_date=older_start,
                        end_date=older_end,
                        historical=True,
                    )
                except Trading212RateLimitError:
                    store.record_partial_history(request.environment, anchor, older_end)
                    raise
                export_paths.append(older_path)
                component_report_ids.append(older_report_id)
                oldest_start = older_start
                if (
                    existing_start
                    and existing_end
                    and existing_end >= oldest_start - timedelta(days=1)
                ):
                    oldest_start = min(oldest_start, existing_start)
                if inspect_export_csv(older_path)["row_count"] == 0:
                    continue
                reconciliation = self._reconcile_exports(
                    export_paths,
                    snapshot.positions,
                    coverage=request.coverage,
                    coverage_note=request.coverage_note,
                )

            if request.strict_reconcile and reconciliation.status != "verified":
                raise Trading212ReconciliationError(
                    f"{request.profile}: strict broker reconciliation failed: "
                    f"{reconciliation.status}",
                    failed_checks=(str(reconciliation.status),),
                )

            snapshot_path = store.write_snapshot(raw_snapshot)
            if cash_transactions is not None:
                if not snapshot.positions:
                    store.write_cash_transactions(
                        cash_transactions,
                        observed_currencies=observed_cash_currencies,
                    )
                else:
                    store.write_cash_transactions(cash_transactions)

            destination = store.consolidated_export_destination(
                report_id=report_id,
                start=oldest_start,
                end=request.export_end,
            )
            try:
                merge_export_csv_files(export_paths, destination)
            except Trading212ExportSchemaError:
                if not snapshot.positions:
                    validate_cash_only_csv_currencies(export_paths)
                raise
            aggregate_report = {
                **report,
                "componentReportIds": list(dict.fromkeys(component_report_ids)),
                "timeFrom": utc_iso(
                    datetime.combine(oldest_start, datetime.min.time(), tzinfo=UTC)
                ),
            }
            store.register_export(
                path=destination,
                environment=request.environment,
                report=aggregate_report,
                account_summary=raw_snapshot["account_summary"],
                reconciliation=reconciliation,
            )

            if oldest_start <= request.history_floor:
                store.partial_history_path.unlink(missing_ok=True)

        return BrokerSyncResult(
            profile=request.profile,
            environment=request.environment,
            snapshot_path=str(snapshot_path),
            export_path=str(destination),
            snapshot=snapshot,
            reconciliation=reconciliation,
            credential_fingerprint=(
                credentials.fingerprint() if request.include_credential_fingerprint else None
            ),
        )

    def snapshot_only(
        self,
        profile: str,
        *,
        environment: str | None = None,
        include_pending_orders: bool = False,
        allow_unreconciled_positions: bool = False,
        reconciliation_attempts: int = 1,
        reconciliation_retry_seconds: float = 5.0,
        selected_profiles: tuple[str, ...] = (),
        prepared: _Read | Exception | None = None,
    ) -> dict:
        """Fetch and persist the broker valuation without starting an export.

        This is intentionally a separate operation from :meth:`sync`: the
        ten-minute path needs a current account value, but an asynchronous
        history export is too expensive and can block the full pipeline.  The
        resulting snapshot is therefore a broker-value observation only; the
        daily export remains the authoritative cash-flow source.
        """

        if reconciliation_attempts < 1:
            raise ValueError("reconciliation_attempts must be at least one")
        if reconciliation_retry_seconds < 0:
            raise ValueError("reconciliation_retry_seconds cannot be negative")

        with self._read(profile, environment, include_pending_orders, prepared) as read:
            _, environment, store, client, raw_snapshot = read
            for attempt in range(reconciliation_attempts):
                if attempt:
                    raw_snapshot = client.snapshot(include_pending_orders=include_pending_orders)
                raw_snapshot = {**raw_snapshot, "environment": environment}
                snapshot = snapshot_from_payload(
                    profile,
                    environment,
                    raw_snapshot,
                    require_positions_match=False,
                )
                reconciliation = broker_snapshot_reconciliation(snapshot)
                if reconciliation.positions_match_investments:
                    break
                if attempt + 1 < reconciliation_attempts:
                    self._wait(reconciliation_retry_seconds)
                    continue
                if not allow_unreconciled_positions:
                    validate_broker_snapshot(snapshot)
            store.bind_account(
                environment, raw_snapshot["account_summary"].get("id"), selected_profiles
            )
            store.write_snapshot(raw_snapshot, intraday=True)
            self._record_live_cash_transactions(client, store, profile)
        return raw_snapshot

    @staticmethod
    def _record_live_cash_transactions(client, store, profile: str) -> None:
        """Keep the newest unledgered cash movements beside the live value.

        Best effort: one page, read after the value so any movement already in
        its cash is present. Without a ledger boundary a single page cannot
        prove it is complete, so nothing is kept and the deposit waits for the
        normal ledger reconciliation.
        """

        reader = getattr(client, "recent_cash_transactions", None)
        writer = getattr(store, "write_live_cash_transactions", None)
        clear = getattr(store, "clear_live_cash_transactions", None)
        if not callable(reader) or not callable(writer) or not callable(clear):
            return
        try:
            known = frozenset(
                str(item.get("reference") or "")
                for item in store.read_cash_transactions()
                if item.get("reference")
            )
            if not known:
                clear()
                return
            items, complete = reader(stop_references=known)
            writer(fetched_at=datetime.now(UTC), items=items, complete=complete)
        except WorkerShutdown:
            raise
        except Exception as exc:
            LOGGER.warning(
                "%s: live cash movements unavailable: %s",
                profile,
                format_exception_summary(exc),
            )
            clear()


__all__ = ["BrokerSyncRequest", "BrokerSyncResult", "Trading212BrokerSync"]
