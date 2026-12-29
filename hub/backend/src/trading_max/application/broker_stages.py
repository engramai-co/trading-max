"""Durable Trading 212 ingestion stage."""

from __future__ import annotations

import os
from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Event

from trading_max.analytics.historical_nav import HistoricalNavError
from trading_max.application.broker_sync import (
    BrokerEnvironmentChanged,
    BrokerSyncRequest,
    Trading212BrokerSync,
)
from trading_max.domain import ArtifactQuality
from trading_max.infrastructure import (
    ContentAddressedArtifactStore,
    SnapshotStore,
    format_task_diagnostic,
)
from trading_max.ingestion.brokers.trading212 import (
    Trading212Error,
    Trading212HTTPError,
    Trading212IdentityError,
    Trading212RateLimitError,
    Trading212ReconciliationError,
    broker_snapshot_reconciliation,
    snapshot_from_payload,
)

from .account_selection import SELECTION_KEY, load_account_data
from .errors import StageExecutionError, WorkerShutdown
from .stages import StageContext, StageResult


def broker_snapshot_key(profile: str, *, intraday: bool) -> str:
    prefix = "raw/trading212/live" if intraday else "raw/trading212"
    return f"{prefix}/{profile}.json"


def _safe_broker_stage_message(profile: str, error_code: str, exc: Exception) -> str:
    status_code = exc.status_code if isinstance(exc, Trading212HTTPError) else None
    failed_checks = exc.failed_checks if isinstance(exc, Trading212ReconciliationError) else None
    base = format_task_diagnostic(
        error_code,
        str(exc),
        exc=exc,
        profile=profile,
        status_code=status_code,
        failed_checks=failed_checks,
    )
    if isinstance(exc, Trading212RateLimitError):
        return f"{base}; retry in {exc.retry_after_seconds} seconds"
    return base


class BrokerSyncStage:
    """Fetch read-only broker data and persist its typed raw boundary."""

    name = "broker.sync"
    version = "broker-sync-v4"
    required_for = frozenset({"all", "accounts", "intraday"})
    dependencies: tuple[str, ...] = ()

    def __init__(
        self,
        state_root: Path,
        artifacts: ContentAddressedArtifactStore,
        *,
        sync: Trading212BrokerSync | None = None,
        profiles: tuple[str, ...] = ("invest", "isa"),
        profiles_loader=None,
        account_fingerprints_loader=None,
        stop_event: Event | None = None,
    ) -> None:
        self.state_root = state_root.expanduser().resolve()
        self.artifacts = artifacts
        self.profiles = profiles
        self.profiles_loader = profiles_loader
        self.account_fingerprints_loader = account_fingerprints_loader
        self.sync = sync or Trading212BrokerSync(
            store_factory=lambda profile: self._store(profile),
            stop_event=stop_event,
        )

    def _store(self, profile: str):
        from trading_max.ingestion.brokers.trading212 import ManagedAccountStore

        return ManagedAccountStore(
            profile,
            data_root=self.state_root / "trading212",
        )

    @staticmethod
    def _window(*, now: datetime | None = None) -> tuple[date, date]:
        today = (now or datetime.now(UTC)).astimezone(UTC).date()
        configured = os.environ.get("TRADING_MAX_BROKER_EXPORT_START", "")
        if configured:
            start = date.fromisoformat(configured)
        else:
            lookback_days = int(os.environ.get("TRADING_MAX_BROKER_EXPORT_LOOKBACK_DAYS", "365"))
            if not 1 <= lookback_days <= 365:
                raise ValueError(
                    "TRADING_MAX_BROKER_EXPORT_LOOKBACK_DAYS must be between 1 and 365"
                )
            start = today - timedelta(days=lookback_days)
        return start, today

    def run(self, context: StageContext) -> StageResult:
        profiles = (
            load_account_data(self.profiles_loader) if self.profiles_loader else self.profiles
        )
        if (
            not profiles
            or any(profile not in {"invest", "isa"} for profile in profiles)
            or len(set(profiles)) != len(profiles)
        ):
            raise StageExecutionError("broker.no_accounts", "connect an account before syncing")
        with ExitStack() as stack:
            if context.trigger == "intraday":
                return self._run_intraday(profiles, stack)
            return self._run_full(profiles, stack)

    def _first_reads(self, profiles, stack):
        if not isinstance(self.sync, Trading212BrokerSync):
            return {}
        try:
            return self.sync.first_reads(tuple(profiles), stack)
        except Trading212IdentityError as exc:
            raise StageExecutionError(exc.code, format_task_diagnostic(exc.code)) from exc

    def _run_full(self, profiles, stack) -> StageResult:
        start, end = self._window()
        collect_fingerprints = self.account_fingerprints_loader is not None
        configured_fingerprints = (
            dict(load_account_data(self.account_fingerprints_loader))
            if collect_fingerprints
            else {}
        )
        synced_fingerprints: dict[str, str] = {}
        fingerprints_complete = collect_fingerprints
        refs = []
        warnings: list[str] = []
        failures: dict[str, StageExecutionError] = {}
        reads = self._first_reads(profiles, stack)
        for profile in profiles:
            request = BrokerSyncRequest(
                profile=profile,
                export_start=start,
                export_end=end,
                include_pending_orders=False,
                strict_reconcile=os.environ.get(
                    "TRADING_MAX_STRICT_BROKER_RECONCILIATION", "true"
                ).lower()
                in {"1", "true", "yes", "on"},
                coverage=os.environ.get("TRADING_MAX_BROKER_RECONCILIATION_COVERAGE", "complete"),
                coverage_note=os.environ.get("TRADING_MAX_BROKER_RECONCILIATION_COVERAGE_NOTE", ""),
                history_floor=date.fromisoformat(
                    os.environ.get("TRADING_MAX_BROKER_EXPORT_FLOOR", "2016-01-01")
                ),
                include_credential_fingerprint=collect_fingerprints,
                selected_profiles=tuple(profiles),
            )
            try:
                result = (
                    self.sync.sync(request, prepared=reads[profile])
                    if reads
                    else self.sync.sync(request)
                )
            except Trading212IdentityError as exc:
                raise StageExecutionError(
                    exc.code, _safe_broker_stage_message(profile, exc.code, exc)
                ) from exc
            except WorkerShutdown:
                raise
            except (HistoricalNavError, BrokerEnvironmentChanged) as exc:
                raise StageExecutionError(
                    exc.code,
                    _safe_broker_stage_message(profile, exc.code, exc),
                    retryable=False,
                ) from exc
            except Exception as exc:
                retryable = (
                    exc.retryable
                    if isinstance(exc, Trading212Error)
                    else not isinstance(exc, ValueError)
                )
                stage_code = (
                    "broker.rate_limited"
                    if isinstance(exc, Trading212RateLimitError)
                    else "broker.sync_failed"
                )
                if not isinstance(
                    exc, (Trading212Error, TimeoutError, ConnectionError, ValueError)
                ):
                    raise StageExecutionError(
                        stage_code,
                        _safe_broker_stage_message(profile, stage_code, exc),
                        retryable=retryable,
                    ) from exc
                failures[profile] = StageExecutionError(
                    stage_code,
                    _safe_broker_stage_message(profile, stage_code, exc),
                    retryable=retryable,
                )
                continue
            if collect_fingerprints:
                actual_secret_fp = getattr(result, "credential_fingerprint", None)
                if isinstance(actual_secret_fp, str) and actual_secret_fp.strip():
                    actual_secret_fp = actual_secret_fp.strip()
                    expected_fp = configured_fingerprints.get(profile)
                    if isinstance(expected_fp, str) and expected_fp and ":" in expected_fp:
                        prefix = expected_fp.rsplit(":", 1)[0]
                        synced_fingerprints[profile] = f"{prefix}:{actual_secret_fp}"
                    else:
                        synced_fingerprints[profile] = f"legacy:0:{actual_secret_fp}"
                else:
                    fingerprints_complete = False
            payload = result.snapshot.model_dump(mode="json", by_alias=False)
            artifact = self.artifacts.put_json(
                key=broker_snapshot_key(profile, intraday=False),
                payload=payload,
                kind="broker_snapshot",
                as_of=result.snapshot.fetched_at.date().isoformat(),
                producer_version=self.version,
                quality=ArtifactQuality(
                    status="verified"
                    if result.reconciliation.status == "verified"
                    else "unverified",
                    coverage=result.reconciliation.status,
                    warnings=warnings,
                ),
            )
            refs.append(artifact.ref)

        if failures:
            if not refs:
                raise next(iter(failures.values()))
            previous = SnapshotStore(self.state_root, artifacts=self.artifacts).latest()
            keys = {ref.key: ref for ref in previous.manifest.artifacts} if previous else {}
            for profile, failure in failures.items():
                prior = keys.get(broker_snapshot_key(profile, intraday=False))
                if prior is None:
                    profiles = tuple(p for p in profiles if p != profile)
                else:
                    refs.append(prior)
                warnings.append(f"{profile} failed: {failure.code}")
        recorded_fingerprints = (
            synced_fingerprints
            if fingerprints_complete and set(synced_fingerprints) == set(profiles)
            else None
        )
        refs.append(
            self._selection(
                profiles,
                account_fingerprints=recorded_fingerprints,
                errors={p: err.code for p, err in failures.items()},
            )
        )
        return StageResult(artifacts=tuple(refs), warnings=tuple(warnings))

    def _selection(
        self,
        profiles,
        *,
        account_fingerprints: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
    ):
        payload: dict[str, object] = {"profiles": list(profiles)}
        if errors:
            payload["sync_errors"] = errors
        if account_fingerprints:
            payload["account_fingerprints"] = dict(sorted(account_fingerprints.items()))
        return self.artifacts.put_json(
            key=SELECTION_KEY,
            payload=payload,
            kind="account_selection",
            producer_version=self.version,
            quality=ArtifactQuality(status="verified"),
        ).ref

    def _run_intraday(self, profiles, stack) -> StageResult:
        """Publish current broker values without requesting history exports."""

        refs = []
        base_warning = (
            "live broker snapshot has no verified cash-flow coverage; "
            "intraday returns remain unverified"
        )
        warnings = [base_warning]
        reads = self._first_reads(profiles, stack)
        for profile in profiles:
            try:
                raw_snapshot = self.sync.snapshot_only(
                    profile,
                    include_pending_orders=False,
                    allow_unreconciled_positions=True,
                    reconciliation_attempts=2,
                    reconciliation_retry_seconds=5.0,
                    selected_profiles=tuple(profiles),
                    **({"prepared": reads[profile]} if reads else {}),
                )
                snapshot = snapshot_from_payload(
                    profile,
                    raw_snapshot["environment"],
                    raw_snapshot,
                    require_positions_match=False,
                )
            except Trading212IdentityError as exc:
                raise StageExecutionError(
                    exc.code, _safe_broker_stage_message(profile, exc.code, exc)
                ) from exc
            except WorkerShutdown:
                raise
            except BrokerEnvironmentChanged as exc:
                raise StageExecutionError(
                    exc.code, _safe_broker_stage_message(profile, exc.code, exc)
                ) from exc
            except Exception as exc:
                retryable = (
                    exc.retryable
                    if isinstance(exc, Trading212Error)
                    else not isinstance(exc, ValueError)
                )
                stage_code = (
                    "broker.rate_limited"
                    if isinstance(exc, Trading212RateLimitError)
                    else "broker.intraday_snapshot_failed"
                )
                raise StageExecutionError(
                    stage_code,
                    _safe_broker_stage_message(profile, stage_code, exc),
                    retryable=retryable,
                ) from exc
            reconciliation = broker_snapshot_reconciliation(snapshot)
            profile_warnings = [base_warning]
            if not reconciliation.positions_match_investments:
                warning = (
                    f"{profile}: live position detail differs from the broker account summary "
                    f"by GBP {reconciliation.position_delta_gbp} after a "
                    f"GBP {reconciliation.pie_cash_in_investments_gbp} pie cash adjustment; "
                    "the intraday total remains "
                    "broker-summary authoritative and position-dependent analysis is unchanged"
                )
                warnings.append(warning)
                profile_warnings.append(warning)
            artifact = self.artifacts.put_json(
                key=broker_snapshot_key(profile, intraday=True),
                payload=raw_snapshot,
                kind="broker_snapshot",
                as_of=snapshot.fetched_at.date().isoformat(),
                producer_version=self.version,
                quality=ArtifactQuality(
                    status="unverified",
                    coverage=(
                        "live_snapshot_only; positions_unreconciled"
                        if not reconciliation.positions_match_investments
                        else "live_snapshot_only"
                    ),
                    warnings=profile_warnings,
                ),
            )
            refs.append(artifact.ref)
        refs.append(self._selection(profiles))
        return StageResult(artifacts=tuple(refs), warnings=tuple(warnings))


__all__ = ["BrokerSyncStage"]
