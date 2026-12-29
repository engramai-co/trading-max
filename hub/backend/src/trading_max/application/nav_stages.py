"""Durable account NAV stage."""

from __future__ import annotations

import csv
import errno
import gzip
import io
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from trading_max.analytics.accounts import metrics_from_snapshot_file
from trading_max.analytics.cash_flow_history import AccountCashFlowHistory, account_state_digest
from trading_max.analytics.day_attribution import (
    LONDON,
    DayBaseline,
    ShareMovement,
    ShareMovements,
    baseline_from_accounts,
    observed_day,
    update_day_attribution,
    update_window_attribution,
    window_days,
)
from trading_max.analytics.historical_nav import (
    BrokerSnapshotEvidence,
    HistoricalListingCache,
    HistoricalNavError,
    HistoryLoader,
    parse_broker_snapshot_evidence,
    reconstruct_historical_nav,
)
from trading_max.analytics.intraday import (
    DEFAULT_INTRADAY_RETENTION_DAYS,
    AnchorTimingError,
    IntradayAnchor,
    IntradayAnchorSeries,
    append_intraday_anchor,
    floor_bucket,
    merge_valuation_history,
)
from trading_max.analytics.intraday_reconstruction import (
    CachedIntradayPriceLoader,
    IntradayPriceLoader,
    reconstruct_intraday_account,
)
from trading_max.analytics.ledger import UNSOURCED_POSITION, is_buy, is_sell, load_transactions
from trading_max.analytics.nav import append_valuation
from trading_max.analytics.security_pnl import (
    AccountSecurityPnl,
    mark_security_pnl,
    security_pnl_key,
)
from trading_max.domain import ArtifactQuality
from trading_max.domain.transaction_actions import UNMAPPED_ACTION
from trading_max.infrastructure import (
    ArtifactIntegrityError,
    ContentAddressedArtifactStore,
    SnapshotIntegrityError,
    SnapshotStore,
    StoredArtifact,
)
from trading_max.infrastructure.job_queue import QueueConflict
from trading_max.infrastructure.object_packs import PackIndexMissingError
from trading_max.infrastructure.verified_chunks import ChunkReadError
from trading_max.ingestion.brokers.trading212 import (
    Trading212Error,
    Trading212ExportError,
    latest_cash_transactions_path,
    latest_export_path,
)

from .account_selection import ACCOUNT_PROFILES, SELECTION_KEY, selected_accounts
from .errors import PublicationCancelled, StageExecutionError, WorkerShutdown
from .live_cash_flows import ledger_digest, live_cash_flow_refs
from .stages import StageContext, StageResult


def _upstream_json(
    artifacts: ContentAddressedArtifactStore,
    context: StageContext,
    key: str,
):
    for artifact_id in context.upstream_artifact_ids:
        try:
            ref = artifacts.get_ref(artifact_id)
        except FileNotFoundError:
            continue
        if ref.key == key:
            return artifacts.get_json(artifact_id)
    return None


def _partial_live_sync(artifacts: ContentAddressedArtifactStore, context: StageContext) -> bool:
    if context.scope != "intraday":
        return False
    selection = _upstream_json(artifacts, context, SELECTION_KEY)
    return bool(selection and selection.payload.get("sync_errors"))


def _previous_json(
    artifacts: ContentAddressedArtifactStore,
    snapshots: SnapshotStore,
    key: str,
):
    previous = snapshots.latest()
    if previous is None:
        return None
    ref = next(
        (item for item in previous.manifest.artifacts if item.key == key),
        None,
    )
    if ref is None:
        return None
    try:
        return artifacts.get_json(ref.artifact_id)
    except FileNotFoundError:
        return None


def _missing_business_dates(previous: bytes, current: date) -> bool:
    rows = list(csv.DictReader(io.StringIO(previous.decode("utf-8-sig"))))
    if not rows:
        return False
    last = max(date.fromisoformat(row["Date"]) for row in rows)
    day = last + timedelta(days=1)
    while day < current:
        if day.weekday() < 5:
            return True
        day += timedelta(days=1)
    return False


_EXACT_UTC_SNAPSHOT_RE = re.compile(r"^snapshot_(\d{8}T\d{6})(?:\.\d+)?Z(?:_live)?\.json$")


def _raw_snapshot_keys(profile: str) -> tuple[str, str]:
    return (
        f"raw/trading212/{profile}.json",
        f"raw/trading212/live/{profile}.json",
    )


def _metrics_snapshot_key(profile: str) -> str:
    return f"account/{profile}.json"


def _unreadable_os_error(exc: BaseException) -> BaseException | None:
    """Return an underlying storage read failure, distinguishing absence and format corruption."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (ChunkReadError, PackIndexMissingError)):
            return current
        if (
            isinstance(current, OSError)
            and not isinstance(current, (FileNotFoundError, gzip.BadGzipFile))
            and (current.errno is None or current.errno != errno.ENOENT)
        ):
            return current
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        elif not current.__suppress_context__ and current.__context__ is not None:
            stack.append(current.__context__)
    return None


class _ProfileObservationLookup:
    def __init__(self, parent: _HistoricalObservationLookup, profile: str) -> None:
        self._parent = parent
        self._profile = profile

    def local_observations(
        self, day: date, observed_at: str | None
    ) -> list[BrokerSnapshotEvidence]:
        return self._parent.local_observations(self._profile, day, observed_at)

    def prepare_fallback(self, dates: frozenset[date]) -> None:
        self._parent.prepare_fallback(self._profile, dates)

    def fallback_raw_observations(
        self, day: date, observed_at: str | None
    ) -> list[BrokerSnapshotEvidence]:
        return self._parent.fallback_raw_observations(self._profile, day, observed_at)

    def fallback_metrics_observations(
        self, day: date, observed_at: str | None
    ) -> list[BrokerSnapshotEvidence]:
        return self._parent.fallback_metrics_observations(self._profile, day, observed_at)


class _HistoricalObservationLookup:
    """Resolve historical broker observations from local files first, then streaming manifests."""

    def __init__(
        self,
        *,
        artifacts: ContentAddressedArtifactStore,
        snapshots: SnapshotStore,
        state_root: Path | None,
        accounts: Sequence[tuple[str, str]],
        previous_refs: Mapping[str, Any],
    ) -> None:
        self._artifacts = artifacts
        self._snapshots = snapshots
        self._state_root = state_root
        self._accounts = tuple(accounts)
        self._previous_refs = previous_refs
        self._completed_profiles: set[str] = set()
        self._local_files_by_profile: dict[str, dict[str, list[Path]]] = {}
        self._manifest_index: dict[tuple[str, str], list[str]] | None = None
        self._indexed_dates_by_key: dict[str, set[str]] = {}
        self._evidence_cache: dict[str, BrokerSnapshotEvidence | None] = {}

    def for_profile(self, profile: str) -> _ProfileObservationLookup:
        return _ProfileObservationLookup(self, profile)

    def mark_completed(self, profile: str) -> None:
        self._completed_profiles.add(profile)
        self._local_files_by_profile.pop(profile, None)

    def _local_index(self, profile: str) -> dict[str, list[Path]]:
        cached = self._local_files_by_profile.get(profile)
        if cached is not None:
            return cached
        by_date: dict[str, list[Path]] = defaultdict(list)
        if self._state_root is not None:
            for root in (
                self._state_root / "trading212",
                self._state_root / "raw" / "trading212",
                self._state_root,
            ):
                folder = root / profile / "snapshots"
                if not folder.is_dir():
                    continue
                try:
                    entries = sorted(folder.iterdir())
                except OSError:
                    continue
                for path in entries:
                    name = path.name
                    if not (name.startswith("snapshot_") and name.endswith(".json")):
                        continue
                    token = name[9:17]
                    if len(token) == 8 and token.isdigit() and path.is_file():
                        by_date[token].append(path)
        result = dict(by_date)
        self._local_files_by_profile[profile] = result
        return result

    def local_observations(
        self, profile: str, day: date, observed_at: str | None
    ) -> list[BrokerSnapshotEvidence]:
        index = self._local_index(profile)
        if not index:
            return []
        tokens = {day.strftime("%Y%m%d")}
        exact_ts: str | None = None
        if observed_at:
            try:
                parsed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    parsed_utc = parsed.astimezone(UTC)
                    tokens.add(parsed_utc.date().strftime("%Y%m%d"))
                    exact_ts = parsed_utc.strftime("%Y%m%dT%H%M%S")
            except ValueError:
                pass
        evidences: list[BrokerSnapshotEvidence] = []
        seen_paths: set[Path] = set()
        seen_evidence: set[BrokerSnapshotEvidence] = set()
        for token in sorted(tokens):
            for path in index.get(token, ()):
                if path in seen_paths:
                    continue
                seen_paths.add(path)
                if exact_ts is not None:
                    match = _EXACT_UTC_SNAPSHOT_RE.match(path.name)
                    if match is not None and match.group(1) != exact_ts:
                        continue
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    continue
                if isinstance(payload, dict):
                    evidence = parse_broker_snapshot_evidence(payload)
                    if (
                        evidence is not None
                        and evidence.kind == "raw"
                        and evidence not in seen_evidence
                    ):
                        seen_evidence.add(evidence)
                        evidences.append(evidence)
        return evidences

    def _previous_native_dates(self, code: str) -> set[str]:
        ref = self._previous_refs.get(f"account/nav/daily_nav_{code.lower()}.csv")
        if ref is None:
            return set()
        try:
            raw_bytes = self._artifacts.get_bytes(ref.artifact_id).path.read_bytes()
            rows = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8-sig")))
            return {
                row["Date"]
                for row in rows
                if row.get("ValuationSource") == "broker_native"
                and row.get("Date")
                and str(row.get("ObservedAt") or "").strip()
            }
        except (OSError, UnicodeError, csv.Error, KeyError, ValueError, ArtifactIntegrityError):
            return set()

    def prepare_fallback(self, profile: str, dates: frozenset[date]) -> None:
        requested = {item.isoformat() for item in dates}
        if not requested:
            return
        dates_by_key: dict[str, set[str]] = {}
        for key in (*_raw_snapshot_keys(profile), _metrics_snapshot_key(profile)):
            missing = requested - self._indexed_dates_by_key.get(key, set())
            if missing:
                dates_by_key[key] = missing
        if not dates_by_key:
            return
        if self._manifest_index is None:
            for other_code, other_profile in self._accounts:
                if other_profile == profile or other_profile in self._completed_profiles:
                    continue
                other_dates = self._previous_native_dates(other_code)
                if not other_dates:
                    continue
                for key in (
                    *_raw_snapshot_keys(other_profile),
                    _metrics_snapshot_key(other_profile),
                ):
                    dates_by_key[key] = set(other_dates)
        scanned = self._snapshots.collect_artifact_ids(dates_by_key=dates_by_key)
        if self._manifest_index is None:
            self._manifest_index = {}
        for pair, artifact_ids in scanned.items():
            existing = self._manifest_index.get(pair)
            if existing is None:
                self._manifest_index[pair] = artifact_ids
            else:
                self._manifest_index[pair] = sorted(set(existing) | set(artifact_ids))
        for key, scanned_dates in dates_by_key.items():
            self._indexed_dates_by_key.setdefault(key, set()).update(scanned_dates)

    def _load_artifact_evidence(self, artifact_id: str) -> BrokerSnapshotEvidence | None:
        if artifact_id in self._evidence_cache:
            return self._evidence_cache[artifact_id]
        try:
            payload = self._artifacts.get_json(artifact_id).payload
        except (
            ArtifactIntegrityError,
            FileNotFoundError,
            UnicodeError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            if _unreadable_os_error(exc) is not None:
                raise
            self._evidence_cache[artifact_id] = None
            return None
        evidence = parse_broker_snapshot_evidence(payload) if isinstance(payload, dict) else None
        self._evidence_cache[artifact_id] = evidence
        return evidence

    def fallback_raw_observations(
        self, profile: str, day: date, _observed_at: str | None
    ) -> list[BrokerSnapshotEvidence]:
        if self._manifest_index is None:
            return []
        day_iso = day.isoformat()
        seen_ids: set[str] = set()
        seen_evidence: set[BrokerSnapshotEvidence] = set()
        evidences: list[BrokerSnapshotEvidence] = []
        for key in _raw_snapshot_keys(profile):
            for artifact_id in self._manifest_index.get((key, day_iso), ()):
                if artifact_id in seen_ids:
                    continue
                seen_ids.add(artifact_id)
                evidence = self._load_artifact_evidence(artifact_id)
                if (
                    evidence is not None
                    and evidence.kind == "raw"
                    and evidence not in seen_evidence
                ):
                    seen_evidence.add(evidence)
                    evidences.append(evidence)
        return evidences

    def fallback_metrics_observations(
        self, profile: str, day: date, _observed_at: str | None
    ) -> list[BrokerSnapshotEvidence]:
        if self._manifest_index is None:
            return []
        day_iso = day.isoformat()
        seen_evidence: set[BrokerSnapshotEvidence] = set()
        evidences: list[BrokerSnapshotEvidence] = []
        for artifact_id in self._manifest_index.get((_metrics_snapshot_key(profile), day_iso), ()):
            evidence = self._load_artifact_evidence(artifact_id)
            if (
                evidence is not None
                and evidence.kind == "metrics"
                and evidence not in seen_evidence
            ):
                seen_evidence.add(evidence)
                evidences.append(evidence)
        return evidences


class AccountNavStage:
    """Backfill or append trusted, cash-flow-aware account NAV histories."""

    name = "accounts.nav"
    version = "nav-v12"
    required_for = frozenset({"all", "accounts"})
    dependencies = ("accounts.snapshot",)

    def __init__(
        self,
        artifacts: ContentAddressedArtifactStore,
        snapshots: SnapshotStore,
        state_root: Path | None = None,
        *,
        history_loader: HistoryLoader | None = None,
    ) -> None:
        self.artifacts = artifacts
        self.snapshots = snapshots
        self.state_root = state_root.expanduser().resolve() if state_root is not None else None
        self.history_loader = history_loader
        self.listing_cache = (
            HistoricalListingCache(self.state_root / "cache" / "nav-listings-v1")
            if self.state_root is not None
            else None
        )

    def _historical_export(self, profile: str) -> Path | None:
        if self.state_root is None:
            return None
        return latest_export_path(
            profile,
            data_root=self.state_root / "trading212",
        )

    def _cash_transactions(self, profile: str) -> Path | None:
        if self.state_root is None:
            return None
        return latest_cash_transactions_path(
            profile,
            data_root=self.state_root / "trading212",
        )

    @classmethod
    def _needs_reconstruction(
        cls,
        previous: bytes | None,
        *,
        producer_version: str | None = None,
    ) -> bool:
        """Return whether a ledger still lacks an eligible reconstruction."""

        if previous is None:
            return True
        if (
            producer_version is not None
            and producer_version.startswith("nav-v")
            and producer_version != cls.version
        ):
            return True
        try:
            rows = list(csv.DictReader(io.StringIO(previous.decode("utf-8-sig"))))
        except (UnicodeError, csv.Error):
            return False
        if not rows:
            return True
        if any(row.get("PerformanceStatus") in {"unavailable_fx", UNMAPPED_ACTION} for row in rows):
            return True
        if any(str(row.get("PerformanceStatus") or "") == "eligible" for row in rows):
            return "ExternalFlowGBP" in rows[0] and "FxEvidence" not in rows[0]
        if any(
            row.get("PerformanceStatus") == UNSOURCED_POSITION
            or (
                str(row.get("ValuationSource") or "") == "synthetic_reconstruction"
                and str(row.get("PerformanceStatus") or "")
                in {"missing_dated_cash_events", "unverified_broker_observation_time"}
            )
            for row in rows
        ):
            return True
        return len(rows) == 1 and (
            not str(rows[0].get("DailyReturn") or "").strip()
            and not str(rows[0].get("TWRWealth") or "").strip()
        )

    def run(self, context: StageContext) -> StageResult:
        pending_writes: list[dict] = []
        warnings: list[str] = []
        failures: list[tuple[str, str, str]] = []
        previous_snapshot = self.snapshots.latest()
        previous_refs = (
            {ref.key: ref for ref in previous_snapshot.manifest.artifacts}
            if previous_snapshot is not None
            else {}
        )
        prior_status = previous_refs.get("account/nav/status.json")
        known = self.artifacts.get_json(prior_status.artifact_id).payload if prior_status else {}
        nav_keys = {f"account/nav/daily_nav_{code.lower()}.csv" for code in ("A", "B")}
        has_existing_nav_ledger = any(key in previous_refs for key in nav_keys)
        accounts_to_run = selected_accounts(self.artifacts, context)
        selection = _upstream_json(self.artifacts, context, SELECTION_KEY)
        sync_errors = selection.payload.get("sync_errors", {}) if selection else {}
        observation_lookup = _HistoricalObservationLookup(
            artifacts=self.artifacts,
            snapshots=self.snapshots,
            state_root=self.state_root,
            accounts=accounts_to_run,
            previous_refs=previous_refs,
        )

        for code, profile in accounts_to_run:
            key = f"account/nav/daily_nav_{code.lower()}.csv"
            account = _upstream_json(
                self.artifacts,
                context,
                f"account/{profile}.json",
            )
            if account is None:
                raise StageExecutionError(
                    "account.snapshot_dependency_missing",
                    f"missing current account artifact for {profile}",
                )

            previous_ref = previous_refs.get(key)
            try:
                previous = (
                    self.artifacts.get_bytes(previous_ref.artifact_id)
                    if previous_ref is not None
                    else None
                )
            except FileNotFoundError as exc:
                raise StageExecutionError(
                    "account.nav_missing",
                    f"trusted NAV artifact is missing for account {code}",
                ) from exc
            if previous is None and has_existing_nav_ledger:
                selection_ref = previous_refs.get(SELECTION_KEY)
                was_selected = (
                    not selection_ref
                    or profile
                    in self.artifacts.get_json(selection_ref.artifact_id).payload["profiles"]
                )
                if was_selected and known.get(code, {}).get("status") != "unavailable":
                    raise StageExecutionError(
                        "account.nav_missing",
                        f"trusted NAV ledger is incomplete for account {code}",
                    )

            if profile in sync_errors and previous is not None:
                failures.append((sync_errors[profile], code, "broker synchronization failed"))
                continue
            in_reconstruction = False
            needs_reconstruction = False
            try:
                previous_bytes = previous.path.read_bytes() if previous is not None else None
                is_initial_baseline = self._needs_reconstruction(
                    previous_bytes,
                    producer_version=(previous_ref.producer_version if previous_ref else None),
                )
                needs_reconstruction = is_initial_baseline
                flow_key = f"account/nav/cash_flows_{code.lower()}.json"
                previous_flows = _previous_json(self.artifacts, self.snapshots, flow_key)
                ledger_source = self._historical_export(profile)
                cash_source = self._cash_transactions(profile)
                source_digest = ledger_digest((ledger_source, cash_source))
                state_digest = account_state_digest(account.payload)
                prior_flows = (
                    AccountCashFlowHistory.model_validate(previous_flows.payload)
                    if previous_flows is not None
                    else None
                )
                current_time = datetime.fromisoformat(
                    str(account.payload["fetched_at"]).replace("Z", "+00:00")
                )
                flow_coverage_current = (
                    prior_flows is not None
                    and prior_flows.verified
                    and prior_flows.source_digest == source_digest
                    and current_time >= prior_flows.covered_until
                    and prior_flows.account_state_digest == state_digest
                )
                can_extend_flows = previous_bytes is not None and any(
                    row.get("PerformanceStatus") == "eligible"
                    for row in csv.DictReader(io.StringIO(previous_bytes.decode("utf-8-sig")))
                )
                awaiting_cash = (
                    prior_flows is not None
                    and not prior_flows.verified
                    and previous_bytes is not None
                    and any(
                        row.get("PerformanceStatus") == "missing_dated_cash_events"
                        for row in csv.DictReader(io.StringIO(previous_bytes.decode("utf-8-sig")))
                    )
                )
                if (
                    not can_extend_flows
                    and not is_initial_baseline
                    and previous_bytes
                    and ledger_source is not None
                    and (prior_flows is None or prior_flows.source_digest != source_digest)
                ):
                    can_extend_flows = awaiting_cash or all(
                        re.fullmatch(r"[+-]?0+(?:[.]0+)?", row.get("MarketValueGBP") or "")
                        for row in csv.DictReader(io.StringIO(previous_bytes.decode("utf-8-sig")))
                    )
                needs_reconstruction = is_initial_baseline or can_extend_flows
                reconstruction = None
                fetched_at = current_time.astimezone(UTC)
                export_path = (
                    ledger_source
                    if is_initial_baseline
                    or (
                        can_extend_flows
                        and (
                            not flow_coverage_current
                            or _missing_business_dates(previous_bytes, fetched_at.date())
                        )
                    )
                    else None
                )
                security_history = None
                security_ref = previous_refs.get(security_pnl_key(code))
                if (
                    export_path is None
                    and flow_coverage_current
                    and can_extend_flows
                    and security_ref
                ):
                    prior = AccountSecurityPnl.model_validate(
                        self.artifacts.get_json(security_ref.artifact_id).payload
                    )
                    if prior.days and prior.days[-1].isoformat() != previous_ref.as_of:
                        export_path = ledger_source
                    else:
                        security_history = mark_security_pnl(
                            prior, account.payload.get("positions", []), fetched_at
                        )
                if export_path is not None:
                    in_reconstruction = True
                    kwargs: dict[str, Any] = (
                        {"history_loader": self.history_loader} if self.history_loader else {}
                    )
                    reconstruction = reconstruct_historical_nav(
                        export_path=export_path,
                        account=account.payload,
                        cash_transactions_path=cash_source,
                        previous_nav=previous_bytes,
                        listing_cache=self.listing_cache,
                        broker_observations=observation_lookup.for_profile(profile),
                        **kwargs,
                    )
                    content = reconstruction.content
                    security_history = reconstruction.securities
                else:
                    raw_cash = account.payload.get("cash_gbp")
                    raw_invested = account.payload.get("investments_value_gbp")
                    content = append_valuation(
                        previous_bytes.decode("utf-8-sig") if previous_bytes is not None else "",
                        date=fetched_at.date().isoformat(),
                        value=account.payload["total_value_gbp"],
                        cash=raw_cash,
                        invested=raw_invested,
                        observed_at=fetched_at.isoformat(),
                        validate_components=(raw_cash is not None and raw_invested is not None),
                    )
            except (
                WorkerShutdown,
                PublicationCancelled,
                QueueConflict,
                sqlite3.OperationalError,
                StageExecutionError,
            ):
                raise
            except HistoricalNavError as exc:
                failures.append((exc.code, code, str(exc)))
                continue
            except (
                Trading212Error,
                OSError,
                UnicodeError,
                csv.Error,
                json.JSONDecodeError,
                ArtifactIntegrityError,
                SnapshotIntegrityError,
            ) as exc:
                failure_code = (
                    "account.nav_reconstruction_failed"
                    if in_reconstruction or needs_reconstruction
                    else "account.nav_invalid"
                )
                failures.append((failure_code, code, str(exc) or type(exc).__name__))
                continue
            except (KeyError, TypeError, ValueError) as exc:
                failure_code = (
                    "account.nav_reconstruction_failed"
                    if in_reconstruction
                    else "account.nav_invalid"
                )
                failures.append((failure_code, code, str(exc) or type(exc).__name__))
                continue
            finally:
                observation_lookup.mark_completed(profile)
            dependency_artifact_ids = [account.ref.artifact_id]
            if previous is not None:
                dependency_artifact_ids.append(previous.ref.artifact_id)
            baseline_warning = (
                f"account {code} NAV initialized from the current verified broker valuation; "
                "performance ratios require a later valuation date"
            )
            reconstruction_warning = (
                f"account {code} history is reconstructed from official broker cash flows and "
                "Yahoo-compatible closes; the latest point is broker-native"
            )
            cash_anchor_warning = (
                f"account {code} has an unsourced negative position; performance ratios are suppressed"
                if reconstruction is not None and not reconstruction.positions_verified
                else f"account {code} {reconstruction.fx_warning}; performance unavailable"
                if reconstruction is not None and reconstruction.fx_warning
                else f"account {code} retains broker valuations without observation timestamps; "
                "same-date cash-flow ordering is unknown, so performance ratios are suppressed"
                if reconstruction is not None and not reconstruction.valuation_timing_verified
                else f"account {code} has unmapped ledger actions. Returns spanning them are unavailable"
                if reconstruction is not None and reconstruction.has_unmapped_actions
                else f"account {code} reconstructed cash differs from the broker by GBP "
                f"{abs(reconstruction.broker_anchor_cash_adjustment_gbp):.2f}; "
                "the broker-native terminal value is retained, but performance ratios "
                "are suppressed rather than inferred"
                if reconstruction is not None
                and not reconstruction.performance_eligible
                and reconstruction.broker_anchor_cash_adjustment_gbp is not None
                else None
            )
            if reconstruction is None and awaiting_cash:
                cash_anchor_warning = f"account {code} returns await dated cash events"
            warning = reconstruction_warning if reconstruction is not None else baseline_warning
            if is_initial_baseline and reconstruction is None:
                warnings.append(warning)
            if cash_anchor_warning is not None:
                warnings.append(cash_anchor_warning)
            quality_warnings = (
                [reconstruction_warning, cash_anchor_warning]
                if cash_anchor_warning is not None
                else [warning]
                if reconstruction is not None or is_initial_baseline
                else []
            )
            price_warnings = (
                reconstruction.stale_prices
                if reconstruction is not None
                else tuple(w for w in previous_ref.quality.warnings if w.startswith("stale_price:"))
                if previous_ref is not None and flow_coverage_current
                else ()
            )
            pending_writes.append(
                {
                    "key": key,
                    "code": code,
                    "content": content,
                    "fetched_at": fetched_at,
                    "dependency_artifact_ids": dependency_artifact_ids,
                    "is_initial_baseline": is_initial_baseline,
                    "reconstruction": reconstruction,
                    "security_history": security_history,
                    "cash_anchor_warning": cash_anchor_warning,
                    "quality_warnings": quality_warnings,
                    "price_warnings": price_warnings,
                    "flow_key": flow_key,
                    "prior_flows": prior_flows,
                    "previous_flows": previous_flows,
                    "flow_coverage_current": flow_coverage_current,
                    "source_digest": source_digest,
                    "state_digest": state_digest,
                }
            )
        broker = _upstream_json(self.artifacts, context, "account/broker_snapshot_metrics.json")
        if failures and (not pending_writes or broker is None):
            error_code = (
                "account.nav_reconstruction_failed"
                if any(item[0] == "account.nav_reconstruction_failed" for item in failures)
                else failures[0][0]
            )
            message = "; ".join(f"account {acct}: {msg}" for _, acct, msg in failures)
            raise StageExecutionError(error_code, message)

        refs = []
        if broker is not None:
            codes = {code: err for err, code, _ in failures}
            statuses = {
                code: {"status": "unavailable", "asOf": None, "errorCode": sync_errors[profile]}
                for code, profile in ACCOUNT_PROFILES
                if profile in sync_errors and (code, profile) not in accounts_to_run
            }
            for code, profile in accounts_to_run:
                payload = broker.payload["accounts"][code]
                status = "current"
                if code in codes:
                    key = f"account/nav/daily_nav_{code.lower()}.csv"
                    if key in previous_refs:
                        old = previous_refs.get(f"account/{profile}.json")
                        if old is None:
                            raise StageExecutionError(
                                "account.nav_missing", "missing retained account"
                            )
                        payload = self.artifacts.get_json(old.artifact_id).payload
                        refs.append(previous_refs[key])
                        old_flow = previous_refs.get(f"account/nav/cash_flows_{code.lower()}.json")
                        if old_flow:
                            refs.append(old_flow)
                        status = "retained"
                    else:
                        source = _upstream_json(self.artifacts, context, f"account/{profile}.json")
                        if source is None or source.ref.quality.status != "verified":
                            raise StageExecutionError(
                                "account.nav_invalid", "unverified broker baseline"
                            )
                        stamp = datetime.fromisoformat(
                            payload["fetched_at"].replace("Z", "+00:00")
                        ).astimezone(UTC)
                        content = append_valuation(
                            "ValuationSource,PerformanceStatus\n",
                            date=stamp.date().isoformat(),
                            value=payload["total_value_gbp"],
                            cash=payload["cash_gbp"],
                            invested=payload["investments_value_gbp"],
                            observed_at=stamp.isoformat(),
                            validate_components=True,
                        )
                        refs.append(
                            self.artifacts.put_bytes(
                                key=key,
                                content=content,
                                kind="nav_series",
                                media_type="text/csv",
                                as_of=stamp.date().isoformat(),
                                producer_version=self.version,
                                dependency_artifact_ids=[source.ref.artifact_id],
                                quality=ArtifactQuality(
                                    status="warning", coverage="Broker baseline only"
                                ),
                            ).ref
                        )
                        status = "baseline"
                    reason = (
                        "broker unavailable"
                        if profile in sync_errors
                        else "market history missing"
                        if any(
                            c == code and "no usable market history" in msg
                            for _, c, msg in failures
                        )
                        else "history unavailable"
                    )
                    warnings.append(
                        f"account {code} NAV failed: {codes[code]} ({reason}), {status}"
                    )
                statuses[code] = {
                    "status": status,
                    "asOf": payload["fetched_at"],
                    "errorCode": codes.get(code),
                    "baselineOnly": status == "baseline"
                    or (status == "retained" and known.get(code, {}).get("baselineOnly", False)),
                }
            refs.append(
                self.artifacts.put_json(
                    key="account/nav/status.json",
                    payload=statuses,
                    kind="nav_status",
                    producer_version=self.version,
                    quality=ArtifactQuality(
                        status="warning" if failures else "verified", warnings=warnings
                    ),
                ).ref
            )
        for item in pending_writes:
            reconstruction = item["reconstruction"]
            fetched_at = item["fetched_at"]
            is_initial_baseline = item["is_initial_baseline"]
            cash_anchor_warning = item["cash_anchor_warning"]
            quality_warnings = item["quality_warnings"]
            stored = self.artifacts.put_bytes(
                key=item["key"],
                content=item["content"],
                kind="nav_series",
                media_type="text/csv",
                as_of=fetched_at.date().isoformat(),
                producer_version=self.version,
                dependency_artifact_ids=item["dependency_artifact_ids"],
                quality=ArtifactQuality(
                    status=(
                        "warning"
                        if (is_initial_baseline and reconstruction is None)
                        or cash_anchor_warning is not None
                        else "verified"
                    ),
                    coverage=(
                        f"{reconstruction.observations} reconstructed daily valuations; "
                        "terminal broker-native anchor; "
                        + (
                            "cash-flow-complete performance series"
                            if reconstruction.performance_eligible
                            else "performance unavailable because ledger evidence is incomplete"
                        )
                        if reconstruction is not None
                        else "initial broker valuation baseline; no return interval yet"
                        if is_initial_baseline
                        else "broker valuation appended; external flow not inferred"
                    ),
                    warnings=[*quality_warnings, *item["price_warnings"]],
                ),
            )
            refs.append(stored.ref)
            flow_history = (
                reconstruction.cash_flows if reconstruction is not None else item["prior_flows"]
            )
            if flow_history is not None and (
                reconstruction is not None or item["flow_coverage_current"]
            ):
                flows = self.artifacts.put_json(
                    key=item["flow_key"],
                    payload=flow_history.model_copy(
                        update={
                            "source_digest": item["source_digest"],
                            "account_state_digest": item["state_digest"],
                            "covered_until": fetched_at,
                        }
                    ).model_dump(mode="json", by_alias=False),
                    kind="account_cash_flows",
                    as_of=fetched_at.isoformat(),
                    producer_version=self.version,
                    dependency_artifact_ids=[stored.ref.artifact_id],
                    quality=ArtifactQuality(
                        status="verified" if flow_history.verified else "warning",
                        coverage="dated external cash flows using the daily ledger's GBP amounts",
                        warnings=quality_warnings if not flow_history.verified else [],
                    ),
                )
                refs.append(flows.ref)
            elif item["previous_flows"] is not None:
                refs.append(item["previous_flows"].ref)
            if item["security_history"] is not None:
                securities = self.artifacts.put_json(
                    key=security_pnl_key(item["code"]),
                    payload=item["security_history"].model_dump(mode="json", by_alias=False),
                    kind="account_security_pnl",
                    as_of=fetched_at.isoformat(),
                    producer_version=self.version,
                    dependency_artifact_ids=[stored.ref.artifact_id],
                    quality=ArtifactQuality(status="verified"),
                )
                refs.append(securities.ref)
        return StageResult(artifacts=tuple(refs), warnings=tuple(warnings))


VALUATION_HISTORY_KEY = "account/nav/valuation_history.json"


class AccountIntradayNavStage:
    """Publish one valuation history for both broker collection and backfilling."""

    name = "accounts.intraday_nav"
    version = "valuation-history-v7"
    required_for = frozenset({"intraday", "accounts", "all"})
    dependencies = ("accounts.snapshot",)

    def __init__(
        self,
        artifacts: ContentAddressedArtifactStore,
        snapshots: SnapshotStore,
        *,
        interval_seconds: int = 600,
        retention_days: int = DEFAULT_INTRADAY_RETENTION_DAYS,
        state_root: Path | None = None,
        history_loader: IntradayPriceLoader | None = None,
        history_loader_factory=None,
    ) -> None:
        self.artifacts = artifacts
        self.snapshots = snapshots
        self.interval_seconds = interval_seconds
        self.retention_days = retention_days
        self.state_root = state_root
        self.history_loader = history_loader
        self.history_loader_factory = history_loader_factory

    def run(self, context: StageContext) -> StageResult:
        status = _upstream_json(self.artifacts, context, "account/nav/status.json")
        if _partial_live_sync(self.artifacts, context) or (
            status and any(row["status"] != "current" for row in status.payload.values())
        ):
            return StageResult(
                artifacts=(), warnings=("Intraday anchor deferred until accounts align",)
            )
        selection = selected_accounts(self.artifacts, context)
        snapshots_by_code: dict[str, StoredArtifact] = {}
        for code, profile in selection:
            account = _upstream_json(
                self.artifacts,
                context,
                f"account/intraday/{profile}.json",
            ) or _upstream_json(
                self.artifacts,
                context,
                f"account/{profile}.json",
            )
            if account is None:
                raise StageExecutionError(
                    "account.snapshot_dependency_missing",
                    f"missing current account artifact for {profile}",
                )
            snapshots_by_code[code] = account

        accounts = {code: account.payload for code, account in snapshots_by_code.items()}
        source_ids = [account.ref.artifact_id for account in snapshots_by_code.values()]
        dependencies = source_ids.copy()
        previous = _previous_json(
            self.artifacts,
            self.snapshots,
            VALUATION_HISTORY_KEY,
        ) or _previous_json(
            self.artifacts,
            self.snapshots,
            "account/nav/intraday_anchors.json",
        )
        if previous is not None:
            dependencies.append(previous.ref.artifact_id)
        skipped_anchor: str | None = None
        try:
            series = append_intraday_anchor(
                previous.payload if previous is not None else None,
                accounts,
                account_codes=tuple(accounts),
                source_artifact_ids=source_ids,
                interval_seconds=self.interval_seconds,
                retention_days=self.retention_days,
            )
        except AnchorTimingError as exc:
            if context.scope == "intraday" or previous is None:
                raise StageExecutionError("account.intraday_nav_invalid", str(exc)) from exc
            series = IntradayAnchorSeries.model_validate(previous.payload)
            skipped_anchor = f"refresh snapshots add no value point: {exc}"
        except (TypeError, ValueError) as exc:
            raise StageExecutionError(
                "account.intraday_nav_invalid",
                str(exc),
            ) from exc

        warning = (
            "live broker snapshots do not include verified cash-flow coverage; "
            "intraday value changes must not be labelled TWR"
        )
        warnings = [warning]
        if skipped_anchor is not None:
            warnings.append(skipped_anchor)
        market_data = {}
        if context.scope != "intraday" and self.state_root is not None:
            loader = self.history_loader or (
                self.history_loader_factory()
                if self.history_loader_factory
                else CachedIntradayPriceLoader(self.state_root / "cache" / "nav-prices")
            )
            modeled = {}
            observation_lookup = _HistoricalObservationLookup(
                artifacts=self.artifacts,
                snapshots=self.snapshots,
                state_root=self.state_root,
                accounts=(),
                previous_refs={},
            )
            for code, profile in selection:
                try:
                    export = latest_export_path(profile, data_root=self.state_root / "trading212")
                    if export is None:
                        continue
                    modeled[code] = reconstruct_intraday_account(
                        export_path=export,
                        account=accounts[code],
                        history_loader=loader,
                        cash_transactions_path=latest_cash_transactions_path(
                            profile,
                            data_root=self.state_root / "trading212",
                        ),
                        retention_days=self.retention_days,
                        broker_observations=observation_lookup.for_profile(profile),
                    )
                except Exception as exc:
                    warnings.append(f"{profile} intraday reconstruction unavailable: {exc}")
            market_data = getattr(loader, "diagnostics", {})
            fallbacks = [
                key for key, value in market_data.items() if value.get("status") == "fallback"
            ]
            if fallbacks:
                warnings.append("Alpaca fallback: " + ", ".join(sorted(fallbacks)))
            if modeled and all(code in modeled for code in accounts):
                stamps = next(iter(modeled.values())).index
                for frame in modeled.values():
                    stamps = stamps.intersection(frame.index)
                points = []
                for stamp in stamps:
                    rows = {code: frame.loc[stamp] for code, frame in modeled.items()}
                    invest, isa = rows.get("A"), rows.get("B")
                    points.append(
                        IntradayAnchor(
                            observed_at=stamp.to_pydatetime(),
                            bucket_at=floor_bucket(stamp.to_pydatetime(), self.interval_seconds),
                            invest_value_gbp=float(invest.value) if invest is not None else None,
                            isa_value_gbp=float(isa.value) if isa is not None else None,
                            total_value_gbp=float(sum(row.value for row in rows.values())),
                            invest_cash_gbp=float(invest.cash) if invest is not None else None,
                            isa_cash_gbp=float(isa.cash) if isa is not None else None,
                            source="reconstructed",
                            includes_extended_hours=True,
                            cadence_seconds=int(max(row.cadence for row in rows.values())),
                            price_cadence_seconds=int(
                                max(row.price_cadence for row in rows.values())
                            ),
                            source_artifact_ids=source_ids,
                        )
                    )
                series = merge_valuation_history(
                    series,
                    points,
                    generated_at=series.generated_at,
                    interval_seconds=self.interval_seconds,
                    retention_days=self.retention_days,
                    replace_reconstructed=True,
                )
                if not points:
                    warnings.append(
                        "no overlapping intraday market coverage; broker observations retained"
                    )
        stored = self.artifacts.put_json(
            key=VALUATION_HISTORY_KEY,
            payload=series.model_dump(mode="json", by_alias=False),
            kind="intraday_nav",
            as_of=(series.points[-1].observed_at.isoformat() if series.points else None),
            producer_version=self.version,
            dependency_artifact_ids=dependencies,
            quality=ArtifactQuality(
                status="warning",
                coverage=f"{self.retention_days}-day unified observed and reconstructed valuations",
                warnings=warnings,
            ),
        )
        market_refs = []
        if context.scope != "intraday":
            market_refs.append(
                self.artifacts.put_json(
                    key="account/nav/market_data.json",
                    kind="market_data_provenance",
                    producer_version=self.version,
                    payload={
                        "generated_at": series.generated_at.isoformat(),
                        "baseline": "yahoo",
                        "enhancement": "alpaca" if market_data else None,
                        "feeds": market_data,
                    },
                    dependency_artifact_ids=dependencies,
                ).ref
            )
        flow_refs = (
            live_cash_flow_refs(
                self.artifacts,
                self.snapshots,
                self.state_root,
                snapshots_by_code,
                self.version,
            )
            if context.scope == "intraday"
            else []
        )
        return StageResult(
            artifacts=(stored.ref, *market_refs, *flow_refs),
            warnings=tuple(warnings),
            metadata={
                "market_data": market_data,
                "anchor_count": len(series.points),
                "flow_unverified_count": sum(
                    point.flow_status != "verified" for point in series.points
                ),
            },
        )


DAY_BASELINE_KEY = "account/attribution/day_baseline.json"
DAY_ATTRIBUTION_KEY = "account/attribution/day.json"
WINDOW_BASELINES_KEY = "account/attribution/window_baselines.json"
WINDOW_ATTRIBUTION_KEY = "account/attribution/window.json"
OPENING_CANDIDATES = 12


@lru_cache(maxsize=4)
def broker_share_movements(path: Path, modified_ns: int, size: int) -> ShareMovements:
    """Index executed buys, sells and split legs once per official export revision."""
    rows = load_transactions([path]).fillna({"ISIN": ""})
    result = defaultdict(list)
    for _, row in rows.iterrows():
        label = str(row["Action"]).strip().lower()
        if is_buy(label):
            action = "buy"
        elif is_sell(label):
            action = "sell"
        elif label in ("stock split close", "stock split open"):
            action = "split_close" if label.endswith("close") else "split_open"
        else:
            continue
        quantity = Decimal(str(row["Shares"]))
        result[str(row["Ticker"]).upper()].append(
            ShareMovement(
                row["Time"].to_pydatetime(),
                str(row.get("ISIN") or ""),
                action,
                quantity if quantity.is_finite() else Decimal(0),
            )
        )
    return {
        key: tuple(sorted(moves, key=lambda m: (m.observed_at, m.action == "split_open")))
        for key, moves in result.items()
    }


def load_share_movements(
    state_root: Path | None, profiles: dict[str, str]
) -> tuple[dict[str, ShareMovements], list[str]]:
    movements = {}
    warnings = []
    if state_root is not None:
        for code, profile in profiles.items():
            try:
                path = latest_export_path(profile, data_root=state_root / "trading212")
                if path:
                    stat = path.stat()
                    movements[code] = broker_share_movements(path, stat.st_mtime_ns, stat.st_size)
            except (OSError, ValueError, Trading212ExportError):
                warnings.append(
                    f"{code}: trade and split export unavailable; using broker position basis"
                )
    return movements, warnings


class AccountDayAttributionStage:
    """Attribute each position's change over the trading day and the 5D window."""

    name = "accounts.day_attribution"
    version = "day-attribution-v7"
    required_for = frozenset({"intraday", "accounts", "all"})
    dependencies = ("accounts.snapshot",)

    def __init__(
        self,
        artifacts: ContentAddressedArtifactStore,
        snapshots: SnapshotStore,
        *,
        state_root: Path | None = None,
    ) -> None:
        self.artifacts = artifacts
        self.snapshots = snapshots
        self.state_root = state_root.expanduser().resolve() if state_root else None

    def _day_snapshots(self, profile: str, day: date) -> list[Path]:
        """Raw broker snapshots taken on a London day, oldest first."""

        if self.state_root is None:
            return []
        prefixes = (
            (day - timedelta(days=1)).strftime("snapshot_%Y%m%d"),
            day.strftime("snapshot_%Y%m%d"),
        )
        found: list[tuple[datetime, Path]] = []
        for root in (
            self.state_root / "trading212",
            self.state_root / "raw" / "trading212",
            self.state_root,
        ):
            folder = root / profile / "snapshots"
            if not folder.is_dir():
                continue
            for prefix in prefixes:
                for path in folder.glob(prefix + "*.json"):
                    try:
                        moment = datetime.strptime(path.name[9:24] + "+0000", "%Y%m%dT%H%M%S%z")
                    except ValueError:
                        continue
                    if moment.astimezone(LONDON).date() == day:
                        found.append((moment, path))
        return [path for _, path in sorted(found)]

    def _raw_opening(self, profiles: dict[str, str], day: date) -> DayBaseline | None:
        """The day's first reconciled broker observation for each account."""

        accounts: dict[str, dict] = {}
        for code, profile in profiles.items():
            for path in self._day_snapshots(profile, day)[:OPENING_CANDIDATES]:
                try:
                    metrics = metrics_from_snapshot_file(profile, path)
                except Exception:  # noqa: S112
                    continue
                accounts[code] = metrics.model_dump(mode="json", by_alias=False)
                break
        return baseline_from_accounts(day, accounts)

    def run(self, context: StageContext) -> StageResult:
        if _partial_live_sync(self.artifacts, context):
            return StageResult()
        accounts: dict[str, dict] = {}
        dependencies: list[str] = []
        profiles: dict[str, str] = {}
        for code, profile in selected_accounts(self.artifacts, context):
            profiles[code] = profile
            account = _upstream_json(
                self.artifacts, context, f"account/intraday/{profile}.json"
            ) or _upstream_json(self.artifacts, context, f"account/{profile}.json")
            if account is None:
                raise StageExecutionError(
                    "account.snapshot_dependency_missing",
                    f"missing current account artifact for {profile}",
                )
            accounts[code] = account.payload
            dependencies.append(account.ref.artifact_id)
        if not accounts:
            return StageResult()
        previous = _previous_json(self.artifacts, self.snapshots, DAY_BASELINE_KEY)
        previous_window = _previous_json(self.artifacts, self.snapshots, WINDOW_BASELINES_KEY)
        share_movements, movement_warnings = load_share_movements(self.state_root, profiles)
        try:
            baseline, attribution = update_day_attribution(
                previous.payload if previous is not None else None,
                accounts,
                share_movements=share_movements,
            )
            window_baselines, window = update_window_attribution(
                previous_window.payload if previous_window is not None else None,
                baseline,
                accounts,
                history=lambda day: self._raw_opening(profiles, day),
                share_movements=share_movements,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StageExecutionError("account.day_attribution_invalid", str(exc)) from exc
        missing = set(accounts) - set(attribution.accounts)
        behind = sorted(code for code in missing if observed_day(accounts[code]) != attribution.day)
        reasons = {
            "day attribution unavailable without reconciled positions": sorted(
                missing.difference(behind)
            ),
            f"day attribution waits for a {attribution.day} observation": behind,
        }
        warnings = [
            *movement_warnings,
            *(f"{reason}: {', '.join(codes)}" for reason, codes in reasons.items() if codes),
        ]
        stored_baseline = self.artifacts.put_json(
            key=DAY_BASELINE_KEY,
            payload=baseline.model_dump(mode="json", by_alias=False),
            kind="account_day_baseline",
            as_of=baseline.day.isoformat(),
            producer_version=self.version,
            dependency_artifact_ids=dependencies,
            quality=ArtifactQuality(status="verified"),
        )
        stored = self.artifacts.put_json(
            key=DAY_ATTRIBUTION_KEY,
            payload=attribution.model_dump(mode="json", by_alias=False),
            kind="account_day_attribution",
            as_of=attribution.day.isoformat(),
            producer_version=self.version,
            dependency_artifact_ids=[*dependencies, stored_baseline.ref.artifact_id],
            quality=ArtifactQuality(
                status="warning" if warnings else "verified",
                coverage=f"{len(attribution.accounts)}/{len(accounts)}",
                warnings=warnings,
            ),
        )
        stored_window_baselines = self.artifacts.put_json(
            key=WINDOW_BASELINES_KEY,
            payload=window_baselines.model_dump(mode="json", by_alias=False),
            kind="account_window_baselines",
            as_of=window.day.isoformat(),
            producer_version=self.version,
            dependency_artifact_ids=[*dependencies, stored_baseline.ref.artifact_id],
            quality=ArtifactQuality(status="verified"),
        )
        stored_window = self.artifacts.put_json(
            key=WINDOW_ATTRIBUTION_KEY,
            payload=window.model_dump(mode="json", by_alias=False),
            kind="account_window_attribution",
            as_of=window.day.isoformat(),
            producer_version=self.version,
            dependency_artifact_ids=[*dependencies, stored_window_baselines.ref.artifact_id],
            quality=ArtifactQuality(
                status="verified",
                coverage=f"{len(window_baselines.days)}/{len(window_days(window.day))} days",
            ),
        )
        return StageResult(
            artifacts=(
                stored_baseline.ref,
                stored.ref,
                stored_window_baselines.ref,
                stored_window.ref,
            ),
            warnings=tuple(warnings),
        )


__all__ = ["AccountDayAttributionStage", "AccountIntradayNavStage", "AccountNavStage"]
