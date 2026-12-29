"""Typed API job control plane.

This module is deliberately independent of the historical subprocess bridge.
The API only admits jobs into SQLite; the same stage registry is used by the
dedicated worker and by the opt-in embedded worker used by local workspaces.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from typing import Any

from trading_max.analytics import (
    AccountSnapshotMetrics,
    latest_snapshot_path,
    metrics_from_snapshot_file,
)
from trading_max.analytics.etf_projection import ETF_SUMMARY_KEY, ETFPortfolio
from trading_max.analytics.intraday import DEFAULT_INTRADAY_RETENTION_DAYS
from trading_max.analytics.lookthrough import LookthroughService
from trading_max.application.account_selection import ACCOUNT_PROFILES, SELECTION_KEY
from trading_max.application.broker_stages import broker_snapshot_key
from trading_max.application.stages import StageRegistry
from trading_max.application.taxonomy_stages import RawTaxonomyCatalogProvider
from trading_max.domain import JobRecord as DomainJobRecord
from trading_max.domain import JobStatus as DomainJobStatus
from trading_max.infrastructure import (
    ArtifactIntegrityError,
    ClaimedJob,
    SnapshotIntegrityError,
    SqliteDatabase,
    SqliteJobQueue,
    StoredSnapshot,
    default_migrations_dir,
    format_task_diagnostic,
    redact_text,
    sanitize_cancel_reason,
)
from trading_max.infrastructure.job_queue import AccountEvidence, QueueConflict
from trading_max.reference import (
    CatalogSecurityMaster,
    SecurityDescriptor,
    SecurityMasterCatalog,
    canonical_security_type,
)
from trading_max.research.estimate_history import SCHEDULED_RESEARCH_TRIGGERS, EstimateHistory
from trading_max.research.fundamentals import YFinanceResearchService
from trading_max.research.held_funds import (
    BROKER_SNAPSHOT_KEY,
    LOOKTHROUGH_KEY,
    SECURITY_MASTER_KEY,
    held_fund_positions,
)
from trading_max.research.listing import LONDON, broker_listing
from trading_max.research.market import MarketResearchService
from trading_max.worker import (
    ANALYSIS_LANE_TRIGGERS,
    LIVE_LANE_TRIGGERS,
    MAIN_LANE_TRIGGERS,
    DurableWorker,
)

from .artifacts import ArtifactStore
from .job_errors import JobConflict
from .models import (
    GicsClassification,
    JobRecord,
    JobScope,
    JobStageRecord,
    JobStatus,
    JobTrigger,
    RefreshAttention,
    RefreshFailure,
    SecuritySearchResult,
)
from .projections.broker import (
    broker_observed_at,
    overlay_live_broker_snapshot,
    positions_observed_at,
)
from .watchlist import TICKER_PATTERN, WatchlistStore, magnificent_seven_securities

LOGGER = logging.getLogger(__name__)

StagePlan = list[tuple[str, str]]
StageSpecs = list[tuple[str, str, str]]


_CODE_BY_PROFILE = {profile: code for code, profile in ACCOUNT_PROFILES}


@dataclass(frozen=True, slots=True)
class ScheduledResearchUniverse:
    """Current ticker universe targeted by scheduled research runs."""

    tickers: tuple[str, ...]
    held_direct: tuple[str, ...]
    held_funds: tuple[str, ...]
    broker_known: bool
    effective_broker: dict[str, Any]


def _positive_decimal_or_absent(value: Any) -> bool:
    if value is None:
        return True
    try:
        return Decimal(str(value)) > 0
    except InvalidOperation:
        return True


def position_research_ticker(position: Any) -> str | None:
    """Map an active broker position (model or dict) to its research ticker."""

    if isinstance(position, Mapping):
        quantity = position.get("quantity")
        if quantity is not None:
            if not _positive_decimal_or_absent(quantity):
                return None
        elif not _positive_decimal_or_absent(position.get("current_value_gbp")):
            return None
        broker_ticker = str(position.get("broker_ticker") or "")
        raw_ticker = str(position.get("ticker") or "")
    else:
        quantity = getattr(position, "quantity", None)
        if quantity is not None:
            if not _positive_decimal_or_absent(quantity):
                return None
        elif not _positive_decimal_or_absent(getattr(position, "current_value_gbp", None)):
            return None
        broker_ticker = str(getattr(position, "broker_ticker", "") or "")
        raw_ticker = str(getattr(position, "ticker", "") or "")

    listing = broker_listing(broker_ticker) if broker_ticker else None
    if listing is not None:
        market, symbol = listing.split(":", 1)
        ticker = f"{symbol}.L" if market == LONDON else symbol
    else:
        ticker = raw_ticker.strip().upper()
    return ticker if TICKER_PATTERN.fullmatch(ticker) else None


def latest_raw_account_metrics(data_root: Path, profile: str) -> AccountSnapshotMetrics | None:
    """Load the latest raw broker position snapshot across supported layouts without writing."""

    for root in (
        data_root / "trading212",
        data_root / "raw" / "trading212",
        data_root,
    ):
        try:
            path = latest_snapshot_path(profile, data_root=root)
        except FileNotFoundError:
            continue
        return metrics_from_snapshot_file(profile, path)
    return None


def _account_positions_timestamp(account: Mapping[str, Any]) -> datetime | None:
    raw = positions_observed_at(dict(account))
    if raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    observed = broker_observed_at(dict(account))
    return observed.astimezone(UTC) if observed is not None else None


def resolve_scheduled_research_universe(
    *,
    watchlist_tickers: Sequence[str],
    profiles: Sequence[str],
    canonical_broker: Mapping[str, Any] | None = None,
    live_broker: Mapping[str, Any] | None = None,
    per_profile_broker: Mapping[str, Mapping[str, Any]] | None = None,
    broker_unreadable: bool = False,
    lookthrough: Mapping[str, Any] | None = None,
    etf_summary: Mapping[str, Any] | None = None,
    catalog: CatalogSecurityMaster | None = None,
    data_root: Path | None = None,
    raw_metrics_loader: Callable[[str], AccountSnapshotMetrics | None] | None = None,
    include_direct_holdings: bool = True,
    prefer_raw_on_tie: bool = True,
) -> ScheduledResearchUniverse:
    """Compute the shared research ticker set from watchlist, held funds, and direct holdings."""

    normalized_watchlist = [
        str(ticker).strip().upper() for ticker in watchlist_tickers if str(ticker).strip()
    ]
    raw_profiles = tuple(dict.fromkeys(str(p).strip() for p in profiles if str(p).strip()))
    active_profiles = tuple(p for p in raw_profiles if p in _CODE_BY_PROFILE)
    unknown_profiles = len(active_profiles) != len(raw_profiles)
    if not raw_profiles:
        return ScheduledResearchUniverse(
            tickers=tuple(dict.fromkeys(normalized_watchlist)),
            held_direct=(),
            held_funds=(),
            broker_known=True,
            effective_broker={"accounts": {}},
        )
    if not active_profiles:
        return ScheduledResearchUniverse(
            tickers=tuple(dict.fromkeys(normalized_watchlist)),
            held_direct=(),
            held_funds=(),
            broker_known=False,
            effective_broker={"accounts": {}},
        )

    overlaid: dict[str, Any] = {}
    has_canonical = isinstance(canonical_broker, Mapping) and bool(canonical_broker)
    if has_canonical:
        overlaid = overlay_live_broker_snapshot(
            dict(canonical_broker),  # type: ignore[arg-type]
            dict(live_broker) if isinstance(live_broker, Mapping) else None,
        )
    overlaid_accounts = (
        overlaid.get("accounts") if isinstance(overlaid.get("accounts"), Mapping) else {}
    )
    live_accounts = (
        live_broker.get("accounts")
        if isinstance(live_broker, Mapping) and isinstance(live_broker.get("accounts"), Mapping)
        else {}
    )
    per_profile = per_profile_broker or {}

    chosen_accounts: dict[str, dict[str, Any]] = {}
    direct_tickers: list[str] = []
    any_raw_error = False
    for profile in active_profiles:
        code = _CODE_BY_PROFILE[profile]
        candidates: list[tuple[datetime, int, dict[str, Any]]] = []
        fallback_candidate: dict[str, Any] | None = None

        snap_account = overlaid_accounts.get(code) or overlaid_accounts.get(profile)
        if not (
            isinstance(snap_account, Mapping) and isinstance(snap_account.get("positions"), list)
        ):
            live_only = live_accounts.get(code) or live_accounts.get(profile)
            if (
                isinstance(live_only, Mapping)
                and isinstance(live_only.get("positions"), list)
                and live_only.get("positions_status") in (None, "verified")
            ):
                snap_account = live_only
            else:
                snap_account = None
        if isinstance(snap_account, Mapping) and isinstance(snap_account.get("positions"), list):
            snap_dict = dict(snap_account)
            snap_ts = _account_positions_timestamp(snap_dict)
            if snap_ts is not None:
                candidates.append((snap_ts, 0 if prefer_raw_on_tie else 2, snap_dict))
            elif fallback_candidate is None:
                fallback_candidate = snap_dict

        profile_account = per_profile.get(profile)
        if isinstance(profile_account, Mapping) and isinstance(
            profile_account.get("positions"), list
        ):
            profile_dict = dict(profile_account)
            profile_ts = _account_positions_timestamp(profile_dict)
            if profile_ts is not None:
                candidates.append((profile_ts, 1, profile_dict))
            elif fallback_candidate is None:
                fallback_candidate = profile_dict

        metrics: AccountSnapshotMetrics | None = None
        if raw_metrics_loader is not None or data_root is not None:
            try:
                metrics = (
                    raw_metrics_loader(profile)
                    if raw_metrics_loader is not None
                    else latest_raw_account_metrics(data_root, profile)  # type: ignore[arg-type]
                )
            except (OSError, ValueError, RuntimeError):
                any_raw_error = True
                LOGGER.warning("could not load %s holdings for scheduled research", profile)
                metrics = None
        if metrics is not None:
            raw_dict = (
                metrics.model_dump()
                if callable(getattr(metrics, "model_dump", None))
                else {"positions": list(getattr(metrics, "positions", ()) or ())}
            )
            raw_ts = getattr(metrics, "fetched_at", None)
            if isinstance(raw_ts, datetime):
                raw_ts_utc = (
                    raw_ts.replace(tzinfo=UTC) if raw_ts.tzinfo is None else raw_ts.astimezone(UTC)
                )
                candidates.append((raw_ts_utc, 2 if prefer_raw_on_tie else 0, raw_dict))
            elif fallback_candidate is None or prefer_raw_on_tie:
                fallback_candidate = raw_dict

        chosen = (
            max(candidates, key=lambda item: (item[0], item[1]))[2]
            if candidates
            else fallback_candidate
        )
        if chosen is not None:
            chosen_accounts[code] = chosen
            for position in chosen.get("positions") or ():
                ticker = position_research_ticker(position)
                if ticker is not None:
                    direct_tickers.append(ticker)

    all_profiles_known = not unknown_profiles and all(
        _CODE_BY_PROFILE[profile] in chosen_accounts for profile in active_profiles
    )
    broker_known = not broker_unreadable and not any_raw_error and all_profiles_known
    effective_broker = {"accounts": chosen_accounts}

    held_funds_list: list[str] = []
    if chosen_accounts:
        active_catalog = catalog
        if active_catalog is None and data_root is not None:
            try:
                active_catalog = CatalogSecurityMaster.from_state_root(data_root)
            except (OSError, KeyError, TypeError, ValueError):
                active_catalog = None
        if active_catalog is not None:
            try:
                etf_funds = (
                    ETFPortfolio.model_validate(dict(etf_summary)).funds
                    if isinstance(etf_summary, Mapping) and etf_summary
                    else ()
                )
                funds = held_fund_positions(
                    effective_broker,
                    dict(lookthrough) if isinstance(lookthrough, Mapping) else {},
                    etf_funds,
                    active_catalog,
                )
            except (KeyError, TypeError, ValueError):
                funds = {}
            for fund in funds:
                symbol = fund.ticker.strip().upper()
                if TICKER_PATTERN.fullmatch(symbol):
                    held_funds_list.append(symbol)

    unique_direct = tuple(dict.fromkeys(direct_tickers))
    unique_funds = tuple(dict.fromkeys(held_funds_list))
    combined = [*normalized_watchlist, *unique_funds]
    if include_direct_holdings:
        combined.extend(unique_direct)
    return ScheduledResearchUniverse(
        tickers=tuple(dict.fromkeys(combined)),
        held_direct=unique_direct,
        held_funds=unique_funds,
        broker_known=broker_known,
        effective_broker=effective_broker,
    )


def load_scheduled_research_universe(
    *,
    watchlist_tickers: Sequence[str],
    profiles: Sequence[str],
    read_artifact: Callable[[str], tuple[dict[str, Any] | None, bool]],
    has_snapshot: bool = True,
    data_root: Path | None = None,
    raw_metrics_loader: Callable[[str], AccountSnapshotMetrics | None] | None = None,
    include_direct_holdings: bool = True,
    prefer_raw_on_tie: bool = True,
) -> ScheduledResearchUniverse:
    """Load identical snapshot/per-profile broker inputs for scheduling and freshness evaluation."""

    active_profiles = tuple(
        dict.fromkeys(str(p).strip() for p in profiles if str(p).strip() in _CODE_BY_PROFILE)
    )
    canonical_broker: dict[str, Any] | None = None
    live_broker: dict[str, Any] | None = None
    per_profile_broker: dict[str, dict[str, Any]] = {}
    broker_unreadable = False
    lookthrough: dict[str, Any] | None = None
    etf_summary: dict[str, Any] | None = None
    master_catalog: CatalogSecurityMaster | None = None
    if has_snapshot and active_profiles:
        canonical_broker, canonical_bad = read_artifact(BROKER_SNAPSHOT_KEY)
        live_broker, live_bad = read_artifact("account/intraday/broker_values.json")
        broker_unreadable = canonical_bad or live_bad
        for profile in active_profiles:
            for intraday_flag in (True, False):
                p_payload, p_bad = read_artifact(
                    broker_snapshot_key(profile, intraday=intraday_flag)
                )
                if p_bad:
                    broker_unreadable = True
                elif isinstance(p_payload, dict) and isinstance(p_payload.get("positions"), list):
                    prev = per_profile_broker.get(profile)
                    if prev is None:
                        per_profile_broker[profile] = p_payload
                    else:
                        prev_ts = _account_positions_timestamp(prev)
                        curr_ts = _account_positions_timestamp(p_payload)
                        if curr_ts is not None and (prev_ts is None or curr_ts > prev_ts):
                            per_profile_broker[profile] = p_payload
        lookthrough, _ = read_artifact(LOOKTHROUGH_KEY)
        etf_summary, _ = read_artifact(ETF_SUMMARY_KEY)
        raw_master, master_bad = read_artifact(SECURITY_MASTER_KEY)
        if not master_bad and isinstance(raw_master, dict):
            try:
                master_catalog = CatalogSecurityMaster(
                    SecurityMasterCatalog.model_validate(raw_master)
                )
            except (KeyError, TypeError, ValueError):
                master_catalog = None
    return resolve_scheduled_research_universe(
        watchlist_tickers=watchlist_tickers,
        profiles=profiles,
        canonical_broker=canonical_broker,
        live_broker=live_broker,
        per_profile_broker=per_profile_broker,
        broker_unreadable=broker_unreadable,
        lookthrough=lookthrough,
        etf_summary=etf_summary,
        catalog=master_catalog,
        data_root=data_root,
        raw_metrics_loader=raw_metrics_loader,
        include_direct_holdings=include_direct_holdings,
        prefer_raw_on_tie=prefer_raw_on_tie,
    )


def _structural_number(value: object) -> str:
    try:
        number = Decimal(str(value or 0))
    except InvalidOperation:
        return str(value)
    return format(number.normalize(), "f")


def _structural_projection(payload: dict[str, Any]) -> dict[str, Any] | None:
    accounts = payload.get("accounts")
    if not isinstance(accounts, dict):
        return None
    projection: dict[str, Any] = {}
    for code, account in sorted(accounts.items()):
        if not isinstance(account, dict):
            return None
        positions = account.get("positions")
        if not isinstance(positions, list):
            return None
        normalized_positions = []
        for position in positions:
            if not isinstance(position, dict):
                return None
            normalized_positions.append(
                (
                    str(position.get("isin") or ""),
                    str(position.get("ticker") or "").upper(),
                    _structural_number(position.get("quantity")),
                    _structural_number(position.get("total_cost_gbp")),
                )
            )
        projection[str(code)] = {
            "cash_gbp": _structural_number(account.get("cash_gbp")),
            "positions": sorted(normalized_positions),
        }
    return projection


def performance_refresh_needed(
    store: ArtifactStore, *, verified_accounts: dict[str, dict] | None = None
) -> bool:
    """Compare live and canonical accounts using only structural fields."""

    manifest = store.latest_manifest()
    if manifest is None:
        return False
    try:
        live = (
            store.read_json(manifest.run_id, "account/intraday/broker_values.json")
            if verified_accounts is None
            else {"accounts": verified_accounts}
        )
        canonical = store.read_json(manifest.run_id, "account/broker_snapshot_metrics.json")
    except (FileNotFoundError, TypeError, ValueError):
        return False
    live_projection = _structural_projection(live)
    canonical_projection = _structural_projection(canonical)
    if live_projection is None or canonical_projection is None:
        return False
    if verified_accounts is None and live_projection.keys() != canonical_projection.keys():
        return True
    freshest = {}
    for code, account in live["accounts"].items():
        reference = canonical["accounts"].get(code)
        live_at = broker_observed_at(account)
        canonical_at = broker_observed_at(reference) if reference is not None else None
        if (
            verified_accounts is None
            and live_at is not None
            and canonical_at is not None
            and live_at < canonical_at
        ):
            freshest[code] = reference
            continue
        if live_projection[code] != canonical_projection.get(code):
            return True
        freshest[code] = account
    from trading_max.analytics.cash_flow_history import account_state_digest

    for code in ("A", "B"):
        account = freshest.get(code)
        if account is None:
            continue
        try:
            flows = store.read_json(manifest.run_id, f"account/nav/cash_flows_{code.lower()}.json")
        except (FileNotFoundError, TypeError, ValueError):
            continue
        if (
            isinstance(flows, dict)
            and flows.get("verified") is True
            and flows.get("account_state_digest")
            and flows["account_state_digest"] != account_state_digest(account)
        ):
            return True
    return False


def _sanitize_api_error(
    error_code: str | None,
    error_message: str | None,
    *,
    cancelled: bool = False,
) -> str | None:
    if not error_message:
        return None
    if cancelled or error_code in {"job.cancelled", "job.cancel_requested"}:
        return sanitize_cancel_reason(error_message)
    return format_task_diagnostic(error_code or None, error_message)


def _api_record(record: DomainJobRecord) -> JobRecord:
    trigger: JobTrigger = (
        record.trigger
        if record.trigger
        in {
            "on_demand",
            "nightly",
            "intraday",
            "live",
            "performance",
            "research",
            "reconciliation",
        }
        else "on_demand"
    )
    status = JobStatus(record.status.value)
    stage_codes = [stage.return_code for stage in record.stages if stage.return_code is not None]
    return JobRecord(
        attempts=record.attempts,
        schema_version=2,
        job_id=record.job_id,
        scope=record.scope,
        skip_sync=record.skip_sync,
        trigger=trigger,
        scheduled_for=record.scheduled_for,
        status=status,
        created_at=record.created_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        snapshot_run_id=record.snapshot_run_id,
        return_code=(
            stage_codes[-1] if stage_codes else (0 if status == JobStatus.SUCCEEDED else None)
        ),
        error=_sanitize_api_error(
            record.error_code,
            record.error_message,
            cancelled=record.cancel_requested,
        ),
        tickers=record.tickers,
        stages=[
            JobStageRecord(
                name=stage.name,
                label=stage.label or stage.name,
                idempotency_key=stage.idempotency_key,
                status=stage.status.value,
                started_at=stage.started_at,
                finished_at=stage.finished_at,
                return_code=stage.return_code,
                error=_sanitize_api_error(stage.error_code, stage.error_message),
            )
            for stage in record.stages
        ],
    )


def stage_plan(
    scope: JobScope,
    *,
    skip_sync: bool,
    trigger: JobTrigger = "on_demand",
) -> StagePlan:
    """Declare ordered stage names and operator-facing labels.

    Versions intentionally do not live here. They belong to the executable
    stage registry and are materialized immediately before queue admission.
    """

    if scope == "cfd":
        return [
            ("accounts.cfd", "Build imported CFD ledger and analysis"),
            ("snapshot.publish", "Publish immutable snapshot"),
        ]
    if scope in {"intraday", "live"}:
        if skip_sync:
            raise ValueError("intraday refreshes cannot skip broker sync")
        return [
            ("broker.sync", "Sync broker values"),
            ("accounts.snapshot", "Normalize accounts"),
            ("accounts.intraday_nav", "Append intraday NAV anchor"),
            ("accounts.day_attribution", "Attribute today's position changes"),
            ("snapshot.publish", "Publish immutable snapshot"),
        ]
    if scope == "performance":
        if not skip_sync:
            raise ValueError("performance refreshes must reuse the latest live broker snapshot")
        return [
            ("accounts.snapshot", "Normalize accounts"),
            ("accounts.nav", "Update account NAV"),
            ("accounts.performance", "Calculate account performance"),
            ("snapshot.publish", "Publish immutable snapshot"),
        ]
    stages: StagePlan = []
    if scope in {"all", "accounts"}:
        if not skip_sync:
            stages.append(("broker.sync", "Sync broker data"))
        stages.extend(
            [
                ("accounts.snapshot", "Normalize accounts"),
                (
                    "reference.security_master",
                    "Resolve securities and classify market profiles",
                ),
                ("portfolio.lookthrough", "Calculate portfolio look-through"),
                ("accounts.diluted_cost", "Calculate diluted cost"),
                ("accounts.policy", "Analyze account policy"),
                ("accounts.capital_recovery", "Audit capital recovery"),
                ("accounts.nav", "Update account NAV"),
                ("accounts.intraday_nav", "Reconstruct intraday valuation history"),
                ("accounts.day_attribution", "Attribute today's position changes"),
                ("accounts.cfd", "Build imported CFD ledger and analysis"),
            ]
        )
    if scope == "research" and trigger == "research":
        stages.extend(
            [
                ("accounts.snapshot", "Normalize accounts for look-through"),
                (
                    "reference.security_master",
                    "Resolve securities and classify market profiles",
                ),
                ("portfolio.lookthrough", "Calculate portfolio look-through"),
            ]
        )
    if scope in {"all", "research"}:
        stages.extend(
            [
                ("market.snapshot", "Fetch market data"),
                ("research.fund_prices", "Update fund price history"),
                ("research.taxonomy", "Normalize research taxonomy"),
                ("research.technical", "Update technical research"),
                ("research.options", "Update options research"),
                ("research.adr", "Update ADR research"),
                ("research.fundamentals", "Update fundamentals research"),
                ("research.financials", "Update financial statements"),
                ("research.analyst", "Update analyst consensus research"),
                ("research.valuation", "Update valuation research"),
                ("research.earnings", "Update earnings research"),
            ]
        )
    if scope in {"all", "accounts"}:
        stages.extend(
            [
                ("accounts.performance", "Calculate account performance"),
                ("accounts.review", "Build deterministic account reviews"),
                ("accounts.decisions", "Score buys and sells against what followed"),
            ]
        )
    if scope in {"all", "research"} and trigger in SCHEDULED_RESEARCH_TRIGGERS:
        stages.extend(
            [
                ("research.security_news", "Refresh security news"),
                ("research.macro_calendar", "Refresh official macro calendars"),
            ]
        )
    stages.append(("research.etf_depth", "Update ETF research evidence"))
    stages.append(("snapshot.publish", "Publish immutable snapshot"))
    return stages


def stage_specs(
    registry: StageRegistry,
    scope: JobScope,
    *,
    skip_sync: bool,
    trigger: JobTrigger = "on_demand",
) -> StageSpecs:
    """Bind an admitted plan to the exact executable stage versions."""

    plan = stage_plan(scope, skip_sync=skip_sync, trigger=trigger)
    registry.validate_order([name for name, _label in plan])
    return [(name, registry.get(name).version, label) for name, label in plan]


def reconcile_watchlist_after_job(
    status: DomainJobStatus,
    record: DomainJobRecord,
    *,
    store: ArtifactStore,
    watchlist: WatchlistStore,
) -> None:
    """Reconcile research readiness after a terminal research-bearing job."""

    if record.scope not in {"all", "research"} or not record.tickers:
        return
    if status != DomainJobStatus.SUCCEEDED:
        manifest = store.latest_manifest()
        if manifest is not None:
            watchlist.reconcile(manifest, store, record.tickers)
        else:
            watchlist.set_status(
                record.tickers,
                "failed",
                last_run_id=record.snapshot_run_id,
                error=record.error_message or "Research refresh did not complete",
            )
        return
    manifest = store.latest_manifest()
    if manifest is not None:
        watchlist.reconcile(manifest, store, record.tickers)


def _verified_account_evidence(
    store: ArtifactStore, job: DomainJobRecord, artifact_ids: tuple[str, ...]
) -> dict[str, AccountEvidence]:
    live = job.trigger in LIVE_LANE_TRIGGERS
    if not live and (job.scope not in {"all", "accounts"} or job.skip_sync):
        return {}
    artifacts = store.immutable_artifacts
    by_key = {ref.key: ref for ref in map(artifacts.get_ref, artifact_ids)}
    evidence = {}
    if live:
        ref = by_key.get("account/intraday/broker_values.json")
        if ref is None:
            return {}
        accounts = artifacts.get_json(ref.artifact_id).payload["accounts"]
        for code, account in accounts.items():
            if account.get("positions_status") == "verified" and isinstance(
                account.get("positions"), list
            ):
                observed_at = broker_observed_at(account)
                if observed_at is not None:
                    evidence[code] = AccountEvidence(observed_at, ref.artifact_id)
    else:
        selection = by_key.get(SELECTION_KEY)
        errors = (
            artifacts.get_json(selection.artifact_id).payload.get("sync_errors", {})
            if selection
            else {}
        )
        for code, profile in ACCOUNT_PROFILES:
            if profile in errors:
                continue
            ref = by_key.get(broker_snapshot_key(profile, intraday=False))
            if ref is not None and ref.quality.status == "verified":
                observed_at = broker_observed_at(artifacts.get_json(ref.artifact_id).payload)
                if observed_at is not None:
                    evidence[code] = AccountEvidence(observed_at, ref.artifact_id)
    return evidence


def _synced_account_fingerprints(
    store: ArtifactStore, job: DomainJobRecord, artifact_ids: tuple[str, ...]
) -> dict[str, str] | None:
    if job.trigger in LIVE_LANE_TRIGGERS or job.scope not in {"all", "accounts"} or job.skip_sync:
        return None
    artifacts = store.immutable_artifacts
    for artifact_id in reversed(artifact_ids):
        try:
            ref = artifacts.get_ref(artifact_id)
        except FileNotFoundError:
            continue
        if ref.key != SELECTION_KEY:
            continue
        payload = artifacts.get_json(artifact_id).payload
        profiles = payload.get("profiles")
        raw = payload.get("account_fingerprints")
        if (
            isinstance(profiles, list)
            and profiles
            and all(
                isinstance(profile, str) and profile in {"invest", "isa"} for profile in profiles
            )
            and len(set(profiles)) == len(profiles)
            and isinstance(raw, dict)
            and raw
            and set(raw) == set(profiles)
            and all(
                isinstance(profile, str)
                and profile in {"invest", "isa"}
                and isinstance(fingerprint, str)
                and bool(fingerprint.strip())
                for profile, fingerprint in raw.items()
            )
        ):
            return dict(sorted(raw.items()))
        return None
    return None


def process_account_check(
    queue: SqliteJobQueue, registry: StageRegistry, store: ArtifactStore
) -> None:
    """Recheck verified observations after any active reconciliation finishes."""
    checks = queue.pending_account_checks()
    if not checks or any(
        record.scope in {"all", "accounts"} and not record.skip_sync
        for record in queue.active_records()
    ):
        return
    changed = {}
    for code, evidence in checks.items():
        data = store.immutable_artifacts.get_json(evidence.artifact_id).payload
        if performance_refresh_needed(store, verified_accounts={code: data["accounts"][code]}):
            changed[code] = evidence
    if not changed:
        return
    try:
        queue.enqueue(
            "accounts",
            trigger="performance",
            skip_sync=False,
            stages=stage_specs(registry, "accounts", skip_sync=False, trigger="performance"),
            account_checks=changed,
        )
    except QueueConflict:
        return


class TypedJobManager:
    """SQLite admission/status API for the production typed worker."""

    def __init__(
        self,
        store: ArtifactStore,
        watchlist: WatchlistStore,
        *,
        intraday_interval_seconds: int = 600,
        intraday_retention_days: int = DEFAULT_INTRADAY_RETENTION_DAYS,
        on_snapshot_published: Callable[[StoredSnapshot, str], None] | None = None,
        analysis_stage: Any | None = None,
        embedded_worker: bool = False,
        worker_lease_seconds: int = 300,
        worker_poll_seconds: float = 1.0,
        market_service: MarketResearchService | None = None,
        assistant_enabled: Callable[[], bool] = lambda: False,
        research_service: YFinanceResearchService | None = None,
        lookthrough_service: LookthroughService | None = None,
        taxonomy_provider: RawTaxonomyCatalogProvider | None = None,
        valuation_assumptions=None,
        intraday_history_loader_factory=None,
        broker_profiles_loader=None,
        recompute_broker_profiles_loader=None,
        broker_account_fingerprints_loader=None,
    ) -> None:
        from trading_max.application import TypedWorkerRuntime

        self.store = store
        self.watchlist = watchlist
        self._broker_profiles_loader = broker_profiles_loader
        self._recompute_broker_profiles_loader = recompute_broker_profiles_loader
        self._broker_account_fingerprints_loader = broker_account_fingerprints_loader
        self.database = SqliteDatabase(
            store.data_root / "trading_max.db",
            migrations_dir=default_migrations_dir(),
        )
        self.queue = SqliteJobQueue(self.database)
        self.estimate_history = EstimateHistory(self.database)
        self._stop = threading.Event()
        extras = (analysis_stage,) if analysis_stage is not None else ()
        self.runtime = TypedWorkerRuntime(
            store.data_root,
            intraday_interval_seconds=intraday_interval_seconds,
            intraday_retention_days=intraday_retention_days,
            market_service=market_service,
            assistant_enabled=assistant_enabled,
            research_service=research_service,
            lookthrough_service=lookthrough_service,
            taxonomy_provider=taxonomy_provider,
            valuation_assumptions=valuation_assumptions,
            intraday_history_loader_factory=intraday_history_loader_factory,
            broker_profiles_loader=broker_profiles_loader,
            recompute_broker_profiles_loader=recompute_broker_profiles_loader,
            broker_account_fingerprints_loader=broker_account_fingerprints_loader,
            stop_event=self._stop,
            on_snapshot_published=on_snapshot_published,
            extra_stages=extras,
            estimate_history=self.estimate_history,
        )
        self.registry = self.runtime.registry()
        self._worker_lanes: list[tuple[threading.Thread, SqliteDatabase]] = []
        self._has_analysis_lane = analysis_stage is not None
        if embedded_worker:
            self.start_worker_lanes(
                worker_id="embedded-api-worker",
                lease_seconds=worker_lease_seconds,
                poll_seconds=worker_poll_seconds,
            )

    def start_worker_lanes(
        self,
        *,
        worker_id: str | None,
        lease_seconds: int,
        poll_seconds: float,
        started_at: datetime | None = None,
    ) -> threading.Thread:
        """Start the same trigger-isolated worker lanes for local and dedicated use."""
        lane_started_at = started_at or datetime.now(UTC)
        lanes = [("", MAIN_LANE_TRIGGERS), ("-live", LIVE_LANE_TRIGGERS)]
        if self._has_analysis_lane:
            lanes.append(("-analysis", ANALYSIS_LANE_TRIGGERS))
        for suffix, triggers in lanes:
            database = SqliteDatabase(
                self.database.path, migrations_dir=self.database.migrations_dir
            )
            queue = SqliteJobQueue(database)
            worker = self._build_worker(
                worker_id=f"{worker_id}{suffix}" if suffix else worker_id,
                lease_seconds=lease_seconds,
                queue=queue,
                allowed_triggers=triggers,
                started_at=lane_started_at,
            )
            if not suffix:
                worker_id = worker.worker_id
            thread = threading.Thread(
                target=worker.run_loop,
                args=(self._stop, poll_seconds),
                kwargs={
                    "before_poll": partial(process_account_check, queue, self.registry, self.store)
                }
                if not suffix
                else {},
                name=worker.worker_id,
                daemon=True,
            )
            self._worker_lanes.append((thread, database))
        for thread, _ in self._worker_lanes:
            thread.start()
        return self._worker_lanes[0][0]

    def _stage_specs(
        self,
        scope: JobScope,
        *,
        skip_sync: bool,
        trigger: JobTrigger = "on_demand",
    ) -> StageSpecs:
        return stage_specs(
            self.registry,
            scope,
            skip_sync=skip_sync,
            trigger=trigger,
        )

    def _build_worker(
        self,
        *,
        worker_id: str | None,
        lease_seconds: int,
        queue: SqliteJobQueue | None = None,
        allowed_triggers: tuple[str, ...] | None = None,
        started_at: datetime | None = None,
    ) -> DurableWorker:
        queue = queue if queue is not None else self.queue

        def process_research_follow_up() -> None:
            try:
                if queue.has_research_follow_up():
                    queue.enqueue_watchlist_research(
                        ticker=None,
                        stages=self._stage_specs("research", skip_sync=True),
                        logs_root=self.store.logs_root,
                    )
            except Exception:
                LOGGER.exception("failed to enqueue coalesced research follow-up")

        def finished(status: DomainJobStatus, claimed: ClaimedJob) -> None:
            if status not in {
                DomainJobStatus.SUCCEEDED,
                DomainJobStatus.FAILED,
                DomainJobStatus.INTERRUPTED,
            }:
                return
            record = claimed.record
            LOGGER.log(
                logging.INFO if status == DomainJobStatus.SUCCEEDED else logging.WARNING,
                "refresh finished",
                extra={
                    "request_id": record.job_id,
                    "caller": record.trigger,
                    "status": status.value,
                    "duration_ms": round(
                        (
                            datetime.now(UTC) - (record.started_at or record.created_at)
                        ).total_seconds()
                        * 1000
                    ),
                },
            )
            try:
                reconcile_watchlist_after_job(
                    status, claimed.record, store=self.store, watchlist=self.watchlist
                )
            except Exception:
                LOGGER.exception("failed to reconcile watchlist research status")
            if record.trigger in MAIN_LANE_TRIGGERS:
                process_research_follow_up()

        return DurableWorker(
            queue,
            self.registry,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            on_job_finished=finished,
            before_claim=process_research_follow_up
            if allowed_triggers is None or "on_demand" in allowed_triggers
            else None,
            stop_event=self._stop,
            allowed_triggers=allowed_triggers,
            account_evidence=partial(_verified_account_evidence, self.store),
            synced_accounts=(
                partial(_synced_account_fingerprints, self.store)
                if self._broker_account_fingerprints_loader is not None
                else None
            ),
            started_at=started_at,
        )

    @property
    def active_job_id(self) -> str | None:
        return self.queue.active_job_id()

    def queue_health(self) -> dict[str, object]:
        return self.queue.queue_health()

    def queue_lane_health(self) -> list[dict[str, object]]:
        return self.queue.queue_lane_health()

    def outcomes(self, since: datetime) -> dict[str, object]:
        return self.queue.outcomes(since)

    def performance_refresh_needed(self) -> bool:
        """Return whether verified position-dependent analytics are structurally stale."""
        return performance_refresh_needed(self.store)

    def worker_health(self) -> dict[str, object] | None:
        return self.queue.worker_health()

    def workers_health(self) -> list[dict[str, object]]:
        return self.queue.workers_health()

    def _active_broker_profiles(self) -> tuple[str, ...]:
        if callable(self._broker_profiles_loader):
            return tuple(self._broker_profiles_loader())
        return ("invest", "isa")

    def _latest_account_metrics(self, profile: str) -> AccountSnapshotMetrics | None:
        """Load the latest broker position snapshot across supported layouts."""

        return latest_raw_account_metrics(self.store.data_root, profile)

    def _held_equity_watchlist(self) -> list[SecuritySearchResult]:
        """Resolve current direct stock holdings into a research universe."""

        security_master = CatalogSecurityMaster.from_state_root(self.store.data_root)
        candidates: dict[str, SecuritySearchResult] = {}
        for profile in ("invest", "isa"):
            metrics = self._latest_account_metrics(profile)
            if metrics is None:
                continue
            for position in metrics.positions:
                resolved = security_master.resolve(
                    SecurityDescriptor(
                        ticker=position.ticker,
                        name=position.name,
                        isin=position.isin,
                    )
                )
                provider_info: dict[str, Any] = {}
                security_type = resolved.security_type
                if security_type == "UNKNOWN":
                    try:
                        provider_info = dict(
                            self.runtime.research_service.info_loader(position.ticker)
                        )
                    except Exception:
                        LOGGER.warning(
                            "could not classify first-run holding",
                            exc_info=True,
                        )
                    security_type = canonical_security_type(
                        quote_type=str(provider_info.get("quoteType") or ""),
                    )
                if security_type != "EQUITY":
                    continue
                ticker = (
                    resolved.canonical_ticker
                    if resolved.method != "unresolved"
                    else str(provider_info.get("symbol") or position.ticker)
                )
                entity_key = (
                    resolved.entity_id
                    if resolved.method != "unresolved"
                    else (f"isin:{position.isin}" if position.isin else f"ticker:{ticker}")
                )
                if entity_key in candidates:
                    continue
                gics = (
                    GicsClassification.model_validate(
                        resolved.gics.model_dump(mode="json", by_alias=True)
                    )
                    if resolved.gics is not None
                    else None
                )
                candidates[entity_key] = SecuritySearchResult(
                    ticker=ticker,
                    name=(
                        resolved.entity_name
                        if resolved.method != "unresolved"
                        else str(
                            provider_info.get("longName")
                            or provider_info.get("shortName")
                            or position.name
                            or ticker
                        )
                    ),
                    exchange=str(
                        provider_info.get("exchange")
                        or provider_info.get("fullExchangeName")
                        or "US"
                    ),
                    bloomberg_ticker=f"{ticker} US Equity",
                    figi="",
                    entity_id=entity_key,
                    canonical_ticker=ticker,
                    gics=gics,
                    resolution_method=resolved.method,
                    resolution_confidence=resolved.confidence,
                    identity_source=(
                        resolved.source if resolved.method != "unresolved" else "yahoo-finance"
                    ),
                    security_type=security_type,
                )
        return list(candidates.values())

    def _bootstrap_watchlist(self) -> list[str]:
        """Seed direct holdings, or Mag 7 when the account has no stocks."""

        existing = self.watchlist.tickers()
        if existing:
            return existing
        held_equities = self._held_equity_watchlist()
        securities = held_equities or magnificent_seven_securities()
        seeded = self.watchlist.seed_if_empty(securities)
        tickers = [item.ticker for item in seeded]
        if tickers:
            LOGGER.info(
                "seeded first-run watchlist",
                extra={
                    "source": "direct_holdings" if held_equities else "mag7_fallback",
                    "count": len(tickers),
                },
            )
            return tickers
        return self.watchlist.tickers()

    def _scheduled_universe(
        self,
        *,
        watchlist_tickers: Sequence[str] = (),
        include_direct_holdings: bool = True,
    ) -> ScheduledResearchUniverse:
        manifest = self.store.latest_manifest()

        def read(key: str) -> tuple[dict[str, Any] | None, bool]:
            if manifest is None:
                return None, False
            try:
                payload = self.store.read_json(manifest.run_id, key)
            except FileNotFoundError:
                return None, False
            except (ArtifactIntegrityError, SnapshotIntegrityError, OSError, TypeError, ValueError):
                return None, True
            return (payload, False) if isinstance(payload, dict) else (None, True)

        return load_scheduled_research_universe(
            watchlist_tickers=watchlist_tickers,
            profiles=self._active_broker_profiles(),
            read_artifact=read,
            has_snapshot=manifest is not None,
            data_root=self.store.data_root,
            raw_metrics_loader=self._latest_account_metrics,
            include_direct_holdings=include_direct_holdings,
        )

    def _held_research_tickers(self) -> list[str]:
        """Use direct broker listings without changing the saved watchlist."""
        return list(self._scheduled_universe(include_direct_holdings=True).held_direct)

    def _held_fund_tickers(self) -> list[str]:
        return list(self._scheduled_universe(include_direct_holdings=False).held_funds)

    def submit(
        self,
        scope: JobScope,
        *,
        skip_sync: bool,
        tickers: list[str] | None = None,
        trigger: JobTrigger = "on_demand",
        scheduled_for: datetime | None = None,
    ) -> JobRecord:
        if scope == "performance":
            skip_sync = True
        active_records = self.queue.active_records()
        active_full = next(
            (
                record
                for record in active_records
                if record.trigger not in {"intraday", "live", "system"}
            ),
            None,
        )
        active_intraday = next(
            (record for record in active_records if record.trigger in {"intraday", "live"}),
            None,
        )
        if scope in {"intraday", "live"}:
            if active_intraday is not None:
                raise JobConflict(f"intraday refresh {active_intraday.job_id} is already active")
            trigger = "live" if scope == "live" else "intraday"
        elif active_full is not None:
            raise JobConflict(f"job {active_full.job_id} is already queued or running")
        if scope in {"accounts", "performance", "intraday", "live", "cfd"}:
            research_tickers: list[str] = []
        elif tickers:
            research_tickers = list(dict.fromkeys(tickers))
        else:
            research_tickers = list(
                self._scheduled_universe(
                    watchlist_tickers=self._bootstrap_watchlist(),
                    include_direct_holdings=trigger in SCHEDULED_RESEARCH_TRIGGERS,
                ).tickers
            )
        job_id = secrets.token_hex(16)
        record = self.queue.enqueue(
            scope,
            trigger=trigger,
            skip_sync=skip_sync,
            tickers=research_tickers,
            stages=self._stage_specs(scope, skip_sync=skip_sync, trigger=trigger),
            scheduled_for=scheduled_for,
            log_path=str(self.store.logs_root / "jobs" / f"{job_id}.log"),
            job_id=job_id,
        )
        return _api_record(record)

    def submit_watchlist_research(self, ticker: str) -> JobRecord | None:
        record = self.queue.enqueue_watchlist_research(
            ticker=ticker,
            stages=self._stage_specs("research", skip_sync=True),
            logs_root=self.store.logs_root,
        )
        return _api_record(record) if record is not None else None

    def cancel(self, job_id: str, *, reason: str = "cancelled by operator") -> JobRecord:
        try:
            return _api_record(self.queue.cancel(job_id, reason=reason))
        except KeyError as exc:
            raise FileNotFoundError(str(exc)) from exc

    def get(self, job_id: str, *, include_system: bool = True) -> JobRecord:
        try:
            record = self.queue.get(job_id)
            if not include_system and record.trigger == "system":
                raise FileNotFoundError("Internal job")
            return _api_record(record)
        except KeyError as exc:
            raise FileNotFoundError(str(exc)) from exc

    def list(self, limit: int = 20) -> list[JobRecord]:
        visible = self.queue.list(limit=max(1, limit), include_system=False)
        return [_api_record(record) for record in visible]

    def latest_terminal_jobs(self) -> list[JobRecord]:
        return [_api_record(record) for record in self.queue.latest_terminal_jobs()]

    def latest_refreshes(self) -> tuple[JobRecord | None, JobRecord | None]:
        full, intraday = self.queue.latest_refreshes()
        return (
            _api_record(full) if full is not None else None,
            _api_record(intraday) if intraday is not None else None,
        )

    def synced_account_fingerprints(
        self, job_id: str, snapshot_run_id: str
    ) -> dict[str, str] | None:
        return self.queue.synced_account_fingerprints(job_id, snapshot_run_id)

    def refresh_attention(self, *, now: datetime | None = None) -> RefreshAttention:
        checked_at = now or datetime.now(UTC)
        return RefreshAttention(
            checked_at=checked_at,
            issues=[
                RefreshFailure(
                    scope=streak.scope,
                    consecutive_failures=streak.consecutive_failures,
                    failing_since=streak.failing_since,
                )
                for streak in self.queue.refresh_failure_streaks()
                if streak.consecutive_failures >= 3
                or (
                    streak.consecutive_failures >= 2
                    and checked_at - streak.failing_since >= timedelta(minutes=30)
                )
            ],
        )

    def latest_for_triggers(self, triggers: tuple[str, ...]) -> JobRecord | None:
        record = self.queue.latest_for_triggers(triggers)
        return _api_record(record) if record is not None else None

    def scheduled_attempt(
        self, triggers: tuple[str, ...], scheduled_for: datetime
    ) -> JobRecord | None:
        record = self.queue.scheduled_attempt(triggers, scheduled_for)
        return _api_record(record) if record is not None else None

    def trigger_summary(self, trigger: str) -> tuple[JobRecord | None, dict[str, int]]:
        if trigger not in {
            "on_demand",
            "nightly",
            "intraday",
            "live",
            "performance",
            "research",
            "reconciliation",
            "system",
        }:
            raise ValueError(f"invalid job trigger: {trigger}")
        latest, counts = self.queue.trigger_summary(trigger)
        return (_api_record(latest) if latest is not None else None, counts)

    def log(self, job_id: str, *, max_bytes: int = 200_000) -> str:
        try:
            record = self.queue.get(job_id)
        except KeyError as exc:
            raise FileNotFoundError(str(exc)) from exc
        path = (
            Path(record.log_path)
            if record.log_path
            else (self.store.logs_root / "jobs" / f"{job_id}.log")
        )
        if not path.is_file():
            return ""
        with path.open("rb") as handle:
            size = path.stat().st_size
            if size > max_bytes:
                handle.seek(-max_bytes, 2)
            return redact_text(handle.read().decode("utf-8", errors="replace"))

    def request_stop(self) -> float:
        self._stop.set()
        return time.monotonic() + 2.5

    def close(self, *, deadline: float | None = None) -> bool:
        if deadline is None:
            deadline = self.request_stop()
        for thread, database in self._worker_lanes:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                LOGGER.warning("worker lane is still finishing", extra={"lane": thread.name})
            else:
                database.close()
        stopped = not any(thread.is_alive() for thread, _ in self._worker_lanes)
        if stopped:
            self.database.close()
        return stopped


__all__ = [
    "TypedJobManager",
    "performance_refresh_needed",
    "reconcile_watchlist_after_job",
    "stage_specs",
]
